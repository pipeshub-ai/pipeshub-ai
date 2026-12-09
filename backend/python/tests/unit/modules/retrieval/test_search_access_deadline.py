"""Access-deadline isolation tests for ``RetrievalService``."""
from __future__ import annotations

import asyncio
import contextlib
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


@contextlib.contextmanager
def _trigger_access_timeout_after(
    started: asyncio.Event,
    *,
    max_timeout: float | None = None,
) -> Iterator[None]:
    """Trigger ``await_bounded``'s timeout only after the target mock signals ``started``
    and the wait's timeout fits both the configured allowance and any active route deadline."""
    from app.utils.request_deadline import seconds_left

    real_wait = asyncio.wait
    recorded: list[tuple[float, float | None]] = []

    async def _gated_wait(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        if timeout is None or (max_timeout is not None and timeout > max_timeout):
            return await real_wait(fs, timeout=timeout, return_when=return_when)
        entry_req_left = seconds_left()
        waiter = asyncio.create_task(started.wait())
        try:
            done, _ = await real_wait({*fs, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if waiter in done and not any(t in done for t in fs):
                recorded.append((timeout, entry_req_left))
                return set(), set(fs)
            return {t for t in fs if t in done}, {t for t in fs if t not in done}
        finally:
            if not waiter.done():
                waiter.cancel()

    with patch.object(asyncio, "wait", side_effect=_gated_wait):
        yield

    assert recorded, "expected gated wait to trigger timeout after target started"
    for timeout, entry_req_left in recorded:
        assert timeout > 0
        if max_timeout is not None:
            assert timeout <= max_timeout
        if entry_req_left is not None:
            assert timeout <= entry_req_left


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


async def test_container_query_failed_uses_bounded_record_id_fallback_and_respects_budget(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "2.0")
    order: list[str] = []
    seen_vrid_calls: list[dict[str, object]] = []

    async def get_user_ordered(user_id: str, **_kwargs: object) -> dict[str, object]:
        order.append("user")
        return {"_key": "user-key", "email": f"{user_id}@example.com"}

    async def containers_query_failed(*_args: object, **_kwargs: object) -> AccessibleContainers:
        order.append("containers")
        return AccessibleContainers(fallback_reason="query_failed")

    async def strict_legacy_vrid(**kwargs: object) -> dict[str, str]:
        order.append("legacy_vrid")
        seen_vrid_calls.append(dict(kwargs))
        return {"vr1": "rec1"}

    service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=get_user_ordered)
    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=containers_query_failed)
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=strict_legacy_vrid)
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])

    with patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())):
        result = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1", filter_groups={"apps": ["app1"]},
        )

    assert result["status"] == Status.SUCCESS.value
    assert len(result["searchResults"]) == 1
    assert order == ["user", "containers", "legacy_vrid"]
    assert len(seen_vrid_calls) == 1
    call_kw = seen_vrid_calls[0]
    assert call_kw["raise_on_error"] is True
    assert call_kw["filters"] == {"apps": ["app1"]}
    assert call_kw["exclude_app_ids"] == frozenset()
    assert call_kw["timeout"] is not None and 0 < float(call_kw["timeout"]) <= 2.0

    # Excluded demo apps continue to route through _legacy() with exclusions preserved.
    mod._user_cache.clear()
    seen_vrid_calls.clear()
    with patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset({"demo1"}))):
        excl_res = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1", filter_groups={"apps": ["app1"]},
        )
    assert excl_res["status"] == Status.SUCCESS.value
    assert seen_vrid_calls and seen_vrid_calls[0]["exclude_app_ids"] == frozenset({"demo1"})

    # Successful empty fallback stays a valid no-results outcome, not 503.
    mod._user_cache.clear()
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={})
    with patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())):
        empty_fallback = await service.search_with_filters(queries=["how do I roll back"], user_id="u1", org_id="o1")
    assert empty_fallback["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value

    # Fallback failure maps to 503 PERMISSION_CHECK_UNAVAILABLE.
    mod._user_cache.clear()
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=RuntimeError("db down"))
    with patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())):
        failed_fallback = await _search(service)
    assert failed_fallback["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert failed_fallback["status_code"] == 503

    # Disabled access budget (no finite bound) fails closed without launching unbounded fallback.
    mod._user_cache.clear()
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0")
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"vr1": "rec1"})
    with patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())):
        unbounded = await _search(service)
    assert unbounded["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert service.graph_provider.get_accessible_virtual_record_ids.await_count == 0

    # Disabled local access budget INSIDE a /search request deadline derives a finite fallback allowance.
    mod._user_cache.clear()
    req_fallback_calls: list[dict[str, object]] = []

    async def req_bounded_vrid(**kwargs: object) -> dict[str, str]:
        req_fallback_calls.append(dict(kwargs))
        return {"vr1": "rec1"}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=req_bounded_vrid)
    with (
        deadline_mod.deadline_after(15.0),
        patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())),
    ):
        req_bounded = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1", filter_groups={"apps": ["app1"]},
        )
    assert req_bounded["status"] == Status.SUCCESS.value
    assert len(req_fallback_calls) == 1
    assert req_fallback_calls[0]["raise_on_error"] is True
    assert req_fallback_calls[0]["filters"] == {"apps": ["app1"]}
    assert 0 < float(req_fallback_calls[0]["timeout"]) <= 15.0 - mod._RESPONSE_RESERVE_SECONDS

    # Disabled local access budget with an expired /search request deadline fails closed without fallback.
    mod._user_cache.clear()
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"vr1": "rec1"})
    with (
        deadline_mod.deadline_after(0.0),
        patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())),
    ):
        req_expired = await _search(service)
    assert req_expired["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert service.graph_provider.get_accessible_virtual_record_ids.await_count == 0

    # Budget exhaustion (including provider timeout burning the budget before returning query_failed) fails closed.
    mod._user_cache.clear()
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "2.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    async def provider_timeout_query_failed(*_args: object, **_kwargs: object) -> AccessibleContainers:
        now[0] += 3.0
        return AccessibleContainers(fallback_reason="query_failed")

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=provider_timeout_query_failed)
    with patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())):
        exhausted = await _search(service)
    assert exhausted["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert service.graph_provider.get_accessible_virtual_record_ids.await_count == 0

    # Outer timeout fails closed and cleans up background access tasks without calling fallback.
    mod._user_cache.clear()
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    started = asyncio.Event()
    never = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung_containers(*_args: object, **_kwargs: object) -> AccessibleContainers:
        started.set()
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return AccessibleContainers()

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=hung_containers)
    try:
        with (
            patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())),
            _trigger_access_timeout_after(started),
        ):
            outer_timed_out = await settle(_search(service))
        assert outer_timed_out["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert service.graph_provider.get_accessible_virtual_record_ids.await_count == 0
        await settle(cancelled.wait())
    finally:
        never.set()
        while mod._BACKGROUND_ACCESS_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_ACCESS_TASKS), return_exceptions=True))
            await asyncio.sleep(0)
    assert mod._BACKGROUND_ACCESS_TASKS == set()

    # Container scope_mismatch keeps strict fallback with filters and exclusions.
    mod._user_cache.clear()
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "2.0")
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"other"}), scope_connector_ids=frozenset({"other"})),
    )
    mismatch_calls: list[dict[str, object]] = []

    async def strict_mismatch(**kwargs: object) -> dict[str, str]:
        mismatch_calls.append(dict(kwargs))
        return {"vr1": "rec1"}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=strict_mismatch)
    with patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset())):
        scoped_res = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1", filter_groups={"apps": ["app1"]},
        )
    assert scoped_res["status"] == Status.SUCCESS.value
    assert mismatch_calls and mismatch_calls[0]["filters"] == {"apps": ["app1"]}
    assert mismatch_calls[0]["exclude_app_ids"] == frozenset()
    assert mismatch_calls[0]["raise_on_error"] is True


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

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    started = asyncio.Event()
    never = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung_vrid(*_args: object, **_kwargs: object) -> dict[str, str]:
        started.set()
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"vr1": "rec1"}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=hung_vrid)
    mock_vector_db_service.query_nearest_points.reset_mock()

    try:
        with _trigger_access_timeout_after(started, max_timeout=5.0):
            timed_out = await settle(_search(service))
        assert started.is_set()
        await settle(cancelled.wait())
        assert timed_out["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert timed_out["status_code"] == 503
        assert mock_vector_db_service.query_nearest_points.await_count == 0
    finally:
        never.set()
        while mod._BACKGROUND_ACCESS_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_ACCESS_TASKS), return_exceptions=True))
            await asyncio.sleep(0)
    assert mod._BACKGROUND_ACCESS_TASKS == set()


async def test_hung_post_vector_check_access_returns_503_with_access_span(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])
    started = asyncio.Event()
    never = asyncio.Event()

    async def hung_check(*_args: object, **_kwargs: object) -> AccessCheck:
        started.set()
        await never.wait()
        return AccessCheck(node_ids=frozenset())

    service.graph_provider.check_access = AsyncMock(side_effect=hung_check)

    try:
        with collect_spans() as spans, _trigger_access_timeout_after(started):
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
    finally:
        never.set()
        if deadline_mod._DETACHED_TIMED_OUT_TASKS:
            await settle(asyncio.gather(*list(deadline_mod._DETACHED_TIMED_OUT_TASKS), return_exceptions=True))


async def test_hung_search_lexical_access_budget_raises_permission_unavailable(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    service._capabilities = VectorDBCapabilities(supports_server_side_text_search=True)
    started = asyncio.Event()
    never = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung_containers(*_args: object, **_kwargs: object) -> AccessibleContainers:
        started.set()
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return AccessibleContainers()

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=hung_containers)

    try:
        with _trigger_access_timeout_after(started, max_timeout=5.0):
            with pytest.raises(PermissionVerificationUnavailableError):
                await settle(service.search_lexical(["rollback"], user_id="u1", org_id="o1"))
        assert started.is_set()
        await settle(cancelled.wait())
    finally:
        never.set()
        while mod._BACKGROUND_ACCESS_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_ACCESS_TASKS), return_exceptions=True))
            await asyncio.sleep(0)
    assert mod._BACKGROUND_ACCESS_TASKS == set()


async def test_search_lexical_does_not_charge_sparse_embedding_to_access_budget(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0.05")
    service._capabilities = VectorDBCapabilities(supports_server_side_text_search=True)
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)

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
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    started = asyncio.Event()
    never = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung_user(*_args: object, **_kwargs: object) -> object:
        started.set()
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return None

    service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=hung_user)

    try:
        with collect_spans() as spans, _trigger_access_timeout_after(started, max_timeout=5.0):
            result = await settle(service.search_with_filters(
                queries=["how do I roll back"],
                user_id="u1",
                org_id="o1",
                filter_groups={"recordGroups": ["rg1"]},
            ))
        assert started.is_set()
        await settle(cancelled.wait())
        assert result["status_code"] == 503
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
        assert "access" in spans
    finally:
        never.set()
        while mod._BACKGROUND_ACCESS_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_ACCESS_TASKS), return_exceptions=True))
            await asyncio.sleep(0)
    assert mod._BACKGROUND_ACCESS_TASKS == set()


async def test_record_id_retry_uses_post_vector_allowance_after_pre_budget_spent(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "1.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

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

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    monkeypatch.setattr(mod, "_NOTICE_LOOKUP_TIMEOUT_SECONDS", 2.0)

    order: list[str] = []
    started = asyncio.Event()
    never = asyncio.Event()
    cancelled = asyncio.Event()

    async def check_then_record(*_args: object, **_kwargs: object) -> AccessCheck:
        order.append("check_access")
        return AccessCheck(node_ids=frozenset({"rec1"}), records_by_vrid={"vr1": "rec1"})

    async def hung_notice_gate(*_args: object, **_kwargs: object) -> dict[str, object]:
        order.append("notice_gate")
        started.set()
        try:
            await never.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"gated_app_ids": ["app1"]}

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"vr1": "rec1"})
    service.graph_provider.check_access = AsyncMock(side_effect=check_then_record)
    service.graph_provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=hung_notice_gate)
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point("vr1")]])

    try:
        with deadline_mod.deadline_after(15.0), _trigger_access_timeout_after(started, max_timeout=2.0):
            result = await settle(service.search_with_filters(
                queries=["how do I roll back"],
                user_id="u1",
                org_id="o1",
                time_range={"source_created_after_ms": 1, "source_created_before_ms": 2},
            ))
        assert started.is_set()
        await settle(cancelled.wait())
        assert result["status"] == Status.SUCCESS.value
        assert len(result["searchResults"]) == 1
        assert "accessNotices" not in result
        assert order == ["check_access", "notice_gate"]
    finally:
        never.set()
        while mod._BACKGROUND_NOTICE_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_NOTICE_TASKS), return_exceptions=True))
            await asyncio.sleep(0)
    assert mod._BACKGROUND_NOTICE_TASKS == set()


async def test_optional_notice_hung_cleanup_detaches_outside_response_path(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.permissions import access_status
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    monkeypatch.setattr(mod, "_NOTICE_LOOKUP_TIMEOUT_SECONDS", 2.0)

    allow_cleanup = asyncio.Event()
    gate_started = asyncio.Event()
    gate_cancelled = asyncio.Event()
    apps_started = asyncio.Event()
    apps_cancelled = asyncio.Event()

    async def hung_cleanup_gate(*_args: object, **_kwargs: object) -> dict[str, object]:
        gate_started.set()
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
        with deadline_mod.deadline_after(15.0), _trigger_access_timeout_after(gate_started, max_timeout=2.0):
            result = await settle(service.search_with_filters(
                queries=["how do I roll back"],
                user_id="u1",
                org_id="o1",
                time_range={"source_created_after_ms": 1, "source_created_before_ms": 2},
            ))
        assert gate_started.is_set()
        assert result["status"] == Status.SUCCESS.value
        assert len(result["searchResults"]) == 1
        assert "accessNotices" not in result
        assert len(mod._BACKGROUND_NOTICE_TASKS) >= 1
        await settle(gate_cancelled.wait())
        assert not allow_cleanup.is_set()
    finally:
        allow_cleanup.set()
        if mod._BACKGROUND_NOTICE_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_NOTICE_TASKS), return_exceptions=True))
    assert mod._BACKGROUND_NOTICE_TASKS == set()

    # Verify _notice_apps also stops at its wait budget without awaiting cancellation cleanup.
    allow_cleanup.clear()

    async def hung_cleanup_apps(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        apps_started.set()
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
            _trigger_access_timeout_after(apps_started, max_timeout=2.0),
        ):
            apps_result = await settle(service.search_with_filters(
                queries=["how do I roll back"],
                user_id="u1",
                org_id="o1",
                time_range={"source_created_after_ms": 1, "source_created_before_ms": 2},
            ))
        assert apps_started.is_set()
        assert apps_result["status"] == Status.SUCCESS.value
        assert "accessNotices" not in apps_result
        assert len(mod._BACKGROUND_NOTICE_TASKS) == 1
        await settle(apps_cancelled.wait())
        assert not allow_cleanup.is_set()
    finally:
        allow_cleanup.set()
        if mod._BACKGROUND_NOTICE_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_NOTICE_TASKS), return_exceptions=True))
    assert mod._BACKGROUND_NOTICE_TASKS == set()


async def test_hung_post_vector_check_access_cleanup_returns_503_before_route_deadline(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point()]])
    started = asyncio.Event()
    allow_cleanup = asyncio.Event()
    cleanup_started = asyncio.Event()

    async def hung_cleanup_check(*_args: object, **_kwargs: object) -> AccessCheck:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            raise
        return AccessCheck(node_ids=frozenset())

    service.graph_provider.check_access = AsyncMock(side_effect=hung_cleanup_check)

    try:
        with deadline_mod.deadline_after(15.0), _trigger_access_timeout_after(started, max_timeout=5.0):
            async with asyncio.timeout(15.0):
                result = await settle(_search(service))
        assert result["status_code"] == 503
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert not allow_cleanup.is_set()
        assert len(deadline_mod._DETACHED_TIMED_OUT_TASKS) == 1
        await settle(cleanup_started.wait())
    finally:
        allow_cleanup.set()
        if deadline_mod._DETACHED_TIMED_OUT_TASKS:
            await settle(asyncio.gather(*list(deadline_mod._DETACHED_TIMED_OUT_TASKS), return_exceptions=True))
    assert deadline_mod._DETACHED_TIMED_OUT_TASKS == set()


async def test_hung_pre_vector_access_cleanup_returns_503_before_route_deadline(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    started = asyncio.Event()
    allow_cleanup = asyncio.Event()
    cleanup_started = asyncio.Event()

    async def hung_cleanup_containers(*_args: object, **_kwargs: object) -> AccessibleContainers:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            raise
        return AccessibleContainers()

    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=hung_cleanup_containers)

    try:
        with deadline_mod.deadline_after(15.0), _trigger_access_timeout_after(started, max_timeout=5.0):
            async with asyncio.timeout(15.0):
                result = await settle(_search(service))
        assert result["status_code"] == 503
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert not allow_cleanup.is_set()
        assert len(mod._BACKGROUND_ACCESS_TASKS) == 1
        await settle(cleanup_started.wait())
    finally:
        allow_cleanup.set()
        if mod._BACKGROUND_ACCESS_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_ACCESS_TASKS), return_exceptions=True))
    assert mod._BACKGROUND_ACCESS_TASKS == set()


async def test_end_turn_does_not_block_on_hung_optional_notice_lookup(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.org_context import for_org
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.utils import request_deadline as deadline_mod
    from app.utils import turn_memo

    monkeypatch.setattr(mod, "_NOTICE_LOOKUP_TIMEOUT_SECONDS", 2.0)

    provider = Neo4jProvider(logger=logging.getLogger("test.neo4j"), config_service=MagicMock())
    provider.client = AsyncMock()
    started = asyncio.Event()
    allow_cleanup = asyncio.Event()
    cleanup_started = asyncio.Event()

    async def hung_notice_query(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        started.set()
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
            with deadline_mod.deadline_after(15.0), _trigger_access_timeout_after(started, max_timeout=2.0):
                apps = await settle(service._notice_app_ids(None, {"_key": "uk1"}, "o1", None))
            assert started.is_set()
            assert apps == frozenset()
            await settle(turn_memo.end_turn(lookups))
            await settle(cleanup_started.wait())
            assert not allow_cleanup.is_set()
        finally:
            allow_cleanup.set()
            pending = [
                *list(mod._BACKGROUND_NOTICE_TASKS),
                *list(turn_memo._DETACHED_TURN_TASKS),
                *list(deadline_mod._DETACHED_TIMED_OUT_TASKS),
            ]
            if pending:
                await settle(asyncio.gather(*pending, return_exceptions=True))
                await asyncio.sleep(0)
        assert mod._BACKGROUND_NOTICE_TASKS == set()
        assert turn_memo._DETACHED_TURN_TASKS == set()
        assert deadline_mod._DETACHED_TIMED_OUT_TASKS == set()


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


async def test_narrowing_pass_local_budget_timeout_vs_non_timeout_failures(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.selection_scope import VectorNarrowing
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    plan = VectorNarrowing(key="virtualRecordId", values=["v1", "v2"], chunks=[["c1"], ["c2"]])
    records_by_key = {
        "rec1": dict(_RECORD),
        "rec2": {**_RECORD, "_key": "rec2", "id": "rec2", "virtualRecordId": "vr2"},
    }
    seen_scopes: list[tuple[str, object]] = []

    service.graph_provider.get_records_by_record_ids = AsyncMock(
        side_effect=lambda ids, _org: [records_by_key[i] for i in ids if i in records_by_key],
    )
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"}), scope_connector_ids=frozenset({"app1", "kb1"})),
    )

    # 1. Chunk 2 hits pass-local access budget timeout while narrowing window still has ~7s left:
    #    Chunk 1 verified hits survive with narrowingIncomplete=True and appliedFilters preserved.
    check_calls = 0

    async def chunk2_local_budget_timeout(
        _uk: str, org_id: str, *, virtual_record_ids=(), connector_ids=None, **_kw: object,
    ) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        seen_scopes.append((org_id, connector_ids))
        if check_calls == 2:
            now[0] += 5.0  # Exhausts Chunk 2's 4.8s access budget while ~7s remain of 30s narrowing window.
            raise TimeoutError("chunk 2 check timed out locally")
        granted = {v: ("rec1" if v == "vr1" else "rec2") for v in virtual_record_ids}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    vec_calls = 0

    async def chunk_vectors(*_a: object, **_kw: object) -> list[list[SimpleNamespace]]:
        nonlocal vec_calls
        vec_calls += 1
        must = (mock_vector_db_service.filter_collection.call_args.kwargs.get("must") or {})
        vrid_filter = must.get("virtualRecordId")
        if vrid_filter == ["c1"]:
            now[0] += 18.0  # 12.0s remain of 30s narrowing deadline.
            p1 = _point("vr1")
            p1.degraded = "timeout"
            return [[p1]]
        if vrid_filter == ["vr1"]:
            return [[_point("vr1")]]
        p2 = _point("vr2")
        p2.payload["metadata"]["recordId"] = "rec2"
        return [[p2]]

    service.graph_provider.check_access = AsyncMock(side_effect=chunk2_local_budget_timeout)
    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=chunk_vectors)

    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        chunk_res = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"kb": ["kb1"], "apps": ["app1"], "projectApps": ["app1"]},
        )

    assert chunk_res["status"] == Status.SUCCESS.value
    assert chunk_res["narrowingIncomplete"] is True
    assert chunk_res["searchDegraded"] is True
    assert chunk_res["searchIncomplete"] == f"{mod.SEARCH_DEGRADED_MESSAGE} {mod.SEARCH_NARROWING_CUTOFF_MESSAGE}"
    assert chunk_res["appliedFilters"] == {"kb": ["kb1"], "kb_count": 1}
    assert [h["metadata"]["virtualRecordId"] for h in chunk_res["searchResults"]] == ["vr1"]
    assert vec_calls == 2
    assert seen_scopes == [("o1", frozenset({"app1", "kb1"}))] * 2

    # 2. Fusion pass hits pass-local access budget timeout while narrowing time remains:
    #    Merged Chunk 1 + Chunk 2 verified hits survive with narrowingIncomplete=True.
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"}), scope_connector_ids=frozenset({"app1"})),
    )
    now[0] = 100.0
    check_calls = vec_calls = 0

    async def fusion_local_budget_timeout(
        _uk: str, _org_id: str, *, virtual_record_ids=(), **_kw: object,
    ) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 3:
            now[0] += 5.0  # Exhausts Fusion's 4.4s access budget while ~6s remain of 30s narrowing window.
            raise TimeoutError("fusion check timed out locally")
        granted = {v: ("rec1" if v == "vr1" else "rec2") for v in virtual_record_ids}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    async def fusion_vectors(*_a: object, **_kw: object) -> list[list[SimpleNamespace]]:
        nonlocal vec_calls
        vec_calls += 1
        if vec_calls == 1:
            now[0] += 18.0
            return [[_point("vr1")]]
        if vec_calls == 2:
            now[0] += 1.0  # 11.0s still left of 30s narrowing window when fusion starts.
            p2 = _point("vr2")
            p2.payload["metadata"]["recordId"] = "rec2"
            return [[p2]]
        p3 = _point("vr1")
        return [[p3]]

    service.graph_provider.check_access = AsyncMock(side_effect=fusion_local_budget_timeout)
    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=fusion_vectors)

    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        fusion_res = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"apps": ["app1"], "projectApps": ["app1"]},
        )

    assert fusion_res["status"] == Status.SUCCESS.value
    assert fusion_res["narrowingIncomplete"] is True
    assert {h["metadata"]["virtualRecordId"] for h in fusion_res["searchResults"]} == {"vr1", "vr2"}

    # 3. Budget timeout BEFORE any verified hits (Chunk 1 empty, Chunk 2 times out) retains 503 permission error.
    now[0] = 100.0
    check_calls = vec_calls = 0

    async def chunk1_empty_vectors(*_a: object, **_kw: object) -> list[list[SimpleNamespace]]:
        nonlocal vec_calls
        vec_calls += 1
        if vec_calls == 1:
            now[0] += 10.0
            return []  # Chunk 1 finds no hits -> ACCESSIBLE_RECORDS_NOT_FOUND (no verified hits).
        return [[_point("vr2")]]

    async def chunk2_always_times_out(*_a: object, **_kw: object) -> AccessCheck:
        now[0] += 9.0
        raise TimeoutError("chunk 2 check timed out")

    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=chunk1_empty_vectors)
    service.graph_provider.check_access = AsyncMock(side_effect=chunk2_always_times_out)

    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        no_prior_hits_res = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"apps": ["app1"], "projectApps": ["app1"]},
        )

    assert no_prior_hits_res["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert no_prior_hits_res["status_code"] == 503
    assert no_prior_hits_res["searchResults"] == []

    # 4. Non-timeout permission failure in Chunk 2 AND Fusion is NOT suppressed even after verified hits.
    now[0] = 100.0
    vec_calls = check_calls = 0

    async def non_timeout_chunk2_failure(
        _uk: str, _org_id: str, *, virtual_record_ids=(), **_kw: object,
    ) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 2:
            raise PermissionVerificationUnavailableError("graph unavailable")
        granted = {v: ("rec1" if v == "vr1" else "rec2") for v in virtual_record_ids}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=chunk_vectors)
    service.graph_provider.check_access = AsyncMock(side_effect=non_timeout_chunk2_failure)

    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        non_timeout_chunk_res = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"apps": ["app1"], "projectApps": ["app1"]},
        )

    assert non_timeout_chunk_res["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert non_timeout_chunk_res["status_code"] == 503

    now[0] = 100.0
    vec_calls = check_calls = 0

    async def non_timeout_fusion_failure(
        _uk: str, _org_id: str, *, virtual_record_ids=(), **_kw: object,
    ) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 3:
            raise PermissionVerificationUnavailableError("graph unavailable on fusion")
        granted = {v: ("rec1" if v == "vr1" else "rec2") for v in virtual_record_ids}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=fusion_vectors)
    service.graph_provider.check_access = AsyncMock(side_effect=non_timeout_fusion_failure)

    with (
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        non_timeout_fusion_res = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"apps": ["app1"], "projectApps": ["app1"]},
        )

    assert non_timeout_fusion_res["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert non_timeout_fusion_res["status_code"] == 503


async def test_narrowing_blocked_notice_lookup_preserves_verified_results(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval import degraded_notice
    from app.modules.retrieval.selection_scope import VectorNarrowing
    from app.services.permissions import access_status
    from app.utils import request_deadline as deadline_mod

    plan = VectorNarrowing(key="virtualRecordId", values=["v1", "v2"], chunks=[["c1"], ["c2"]])
    records_by_key = {
        "rec1": dict(_RECORD),
        "rec2": {**_RECORD, "_key": "rec2", "id": "rec2", "virtualRecordId": "vr2"},
    }
    service.graph_provider.get_records_by_record_ids = AsyncMock(
        side_effect=lambda ids, _org: [records_by_key[i] for i in ids if i in records_by_key],
    )
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )

    async def check_by_vrid(*_a: object, virtual_record_ids=(), **_kw: object) -> AccessCheck:
        granted = {v: ("rec1" if v == "vr1" else "rec2") for v in virtual_record_ids}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    service.graph_provider.check_access = AsyncMock(side_effect=check_by_vrid)

    def _pass_vectors() -> AsyncMock:
        async def _q(*_a: object, **_kw: object) -> list[list[SimpleNamespace]]:
            must = (mock_vector_db_service.filter_collection.call_args.kwargs.get("must") or {})
            p2 = _point("vr2")
            p2.payload["metadata"]["recordId"] = "rec2"
            narrow_vals = must.get("recordGroupIds") or must.get("virtualRecordId")
            if narrow_vals in (["c2"], ["vr2"]):
                return [[p2]]
            if must.get("virtualRecordId") == ["vr1", "vr2"]:
                # Distinct fusion ranking (vr2 before vr1) so assertions distinguish the
                # completed fusion answer from the chunk-merged [vr1, vr2] fallback.
                p1_fused = _point("vr1")
                p1_fused.score = 0.85
                p2.score = 0.95
                return [[p2, p1_fused]]
            return [[_point("vr1")]]

        return AsyncMock(side_effect=_q)

    async def _drain_detached() -> None:
        pending = [*list(mod._BACKGROUND_NOTICE_TASKS), *list(deadline_mod._DETACHED_TIMED_OUT_TASKS)]
        if pending:
            await settle(asyncio.gather(*pending, return_exceptions=True))

    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)
    real_wait = asyncio.wait

    orig_notice_timeout = mod._notice_timeout
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "15.0")

    # 1a. Blocked notice lookup in a later chunk pass when remaining narrowing time (0.35s) < notice default (2.0s):
    #     event-coordinated timeout cancels bounded notice work inside pass reserve and preserves Chunk 2 results.
    notice_blocked = asyncio.Event()
    allow_cleanup = asyncio.Event()
    notice_cancelled = asyncio.Event()
    notice_calls = 0
    seen_timeouts: list[float] = []

    async def blocked_read_apps_from_call2(_gp: object, _ids: object) -> list[dict[str, object]]:
        nonlocal notice_calls
        notice_calls += 1
        if notice_calls == 1:
            now[0] = 129.65  # Leave 0.35s of the 30s narrowing window before Chunk 2 starts.
            return []
        notice_blocked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            notice_cancelled.set()
            await allow_cleanup.wait()
            raise
        return []

    async def _wait_notice_timeout(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        if timeout is not None:
            seen_timeouts.append(timeout)
            if timeout == pytest.approx(0.20, abs=0.02):
                waiter = asyncio.create_task(notice_blocked.wait())
                try:
                    done, _ = await real_wait({*fs, waiter}, return_when=asyncio.FIRST_COMPLETED)
                    if waiter in done and not any(t in done for t in fs):
                        return set(), set(fs)
                    return {t for t in fs if t in done}, {t for t in fs if t not in done}
                finally:
                    if not waiter.done():
                        waiter.cancel()
            return await real_wait(fs, timeout=None, return_when=return_when)
        return await real_wait(fs, timeout=None, return_when=return_when)

    chunk_only_plan = VectorNarrowing(key="recordGroupIds", values=["v1", "v2"], chunks=[["c1"], ["c2"]])
    mock_vector_db_service.query_nearest_points = _pass_vectors()
    try:
        with (
            deadline_mod.deadline_after(50.0),
            patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=chunk_only_plan)),
            patch.object(access_status, "read_apps", AsyncMock(side_effect=blocked_read_apps_from_call2)),
            patch.object(asyncio, "wait", side_effect=_wait_notice_timeout),
        ):
            chunk_res = await settle(service.search_with_filters(
                queries=["how do I roll back"], user_id="u1", org_id="o1",
                filter_groups={"projectApps": ["app1"]},
            ))
        assert chunk_res["status"] == Status.SUCCESS.value
        assert {h["metadata"]["virtualRecordId"] for h in chunk_res["searchResults"]} == {"vr1", "vr2"}
        assert "accessNotices" not in chunk_res
        assert any(t == pytest.approx(0.20) for t in seen_timeouts)
        await settle(notice_cancelled.wait())
        assert mod._BACKGROUND_NOTICE_TASKS
    finally:
        allow_cleanup.set()
        await _drain_detached()
    assert mod._BACKGROUND_NOTICE_TASKS == set()
    assert deadline_mod._DETACHED_TIMED_OUT_TASKS == set()

    # 1b. Blocked notice lookup in the fusion pass when remaining narrowing time < notice default:
    #     fusion result survives cleanly without leaking tasks.
    now[0] = 100.0
    notice_blocked.clear()
    allow_cleanup.clear()
    notice_cancelled.clear()
    notice_calls = 0
    seen_timeouts.clear()

    async def blocked_read_apps_on_fusion(_gp: object, _ids: object) -> list[dict[str, object]]:
        nonlocal notice_calls
        notice_calls += 1
        if notice_calls == 1:
            return []
        if notice_calls == 2:
            now[0] = 129.65  # Leave 0.35s of the 30s narrowing window before Fusion starts.
            return []
        notice_blocked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            notice_cancelled.set()
            await allow_cleanup.wait()
            raise
        return []

    mock_vector_db_service.query_nearest_points = _pass_vectors()
    try:
        with (
            deadline_mod.deadline_after(50.0),
            patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
            patch.object(access_status, "read_apps", AsyncMock(side_effect=blocked_read_apps_on_fusion)),
            patch.object(asyncio, "wait", side_effect=_wait_notice_timeout),
        ):
            res = await settle(service.search_with_filters(
                queries=["how do I roll back"], user_id="u1", org_id="o1",
                filter_groups={"projectApps": ["app1"]},
            ))
        assert res["status"] == Status.SUCCESS.value
        assert "narrowingIncomplete" not in res
        assert [h["metadata"]["virtualRecordId"] for h in res["searchResults"]] == ["vr2", "vr1"]
        assert {h["metadata"]["virtualRecordId"] for h in res["searchResults"]} == {"vr1", "vr2"}
        assert "accessNotices" not in res
        assert any(t == pytest.approx(0.20) for t in seen_timeouts)
        await settle(notice_cancelled.wait())
        assert mod._BACKGROUND_NOTICE_TASKS
    finally:
        allow_cleanup.set()
        await _drain_detached()
    assert mod._BACKGROUND_NOTICE_TASKS == set()
    assert deadline_mod._DETACHED_TIMED_OUT_TASKS == set()

    # 2. Even when an outer pass timeout wins the race while trailing optional notices wait,
    #    budget.completed_answer preserves the already-verified fusion result and cancels the notice cleanly.
    now[0] = 100.0
    notice_blocked.clear()
    allow_cleanup.clear()
    notice_cancelled.clear()
    notice_calls = 0
    seen_timeouts.clear()
    monkeypatch.setattr(mod, "_notice_timeout", lambda: 10.0)

    async def _wait_outer_pass_timeout(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        if timeout is not None:
            seen_timeouts.append(timeout)
            if timeout == pytest.approx(0.35, abs=0.02):
                await notice_blocked.wait()
                return set(), set(fs)
            return await real_wait(fs, timeout=None, return_when=return_when)
        return await real_wait(fs, timeout=None, return_when=return_when)

    mock_vector_db_service.query_nearest_points = _pass_vectors()
    try:
        with (
            deadline_mod.deadline_after(50.0),
            patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
            patch.object(access_status, "read_apps", AsyncMock(side_effect=blocked_read_apps_on_fusion)),
            patch.object(asyncio, "wait", side_effect=_wait_outer_pass_timeout),
        ):
            raced = await settle(service.search_with_filters(
                queries=["how do I roll back"], user_id="u1", org_id="o1",
                filter_groups={"projectApps": ["app1"]},
            ))
        assert raced["status"] == Status.SUCCESS.value
        assert "narrowingIncomplete" not in raced
        assert [h["metadata"]["virtualRecordId"] for h in raced["searchResults"]] == ["vr2", "vr1"]
        assert {h["metadata"]["virtualRecordId"] for h in raced["searchResults"]} == {"vr1", "vr2"}
        await settle(notice_cancelled.wait())
        assert mod._BACKGROUND_NOTICE_TASKS or deadline_mod._DETACHED_TIMED_OUT_TASKS
    finally:
        allow_cleanup.set()
        await _drain_detached()
    assert mod._BACKGROUND_NOTICE_TASKS == set()
    assert deadline_mod._DETACHED_TIMED_OUT_TASKS == set()

    # 2b. First-chunk stall during optional notices recovers sink["completed_answer"] once chunking is known.
    now[0] = 100.0
    notice_blocked.clear()
    allow_cleanup.clear()
    notice_cancelled.clear()
    seen_timeouts.clear()

    async def blocked_read_apps_on_first_chunk(_gp: object, _ids: object) -> list[dict[str, object]]:
        notice_blocked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            notice_cancelled.set()
            await allow_cleanup.wait()
            raise
        return []

    async def _wait_first_chunk_timeout(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        if timeout is not None:
            seen_timeouts.append(timeout)
            if timeout == pytest.approx(mod._NARROWING_REQUEST_SECONDS):
                await notice_blocked.wait()
                now[0] = 130.0
                return set(), set(fs)
            return await real_wait(fs, timeout=None, return_when=return_when)
        return await real_wait(fs, timeout=None, return_when=return_when)

    mock_vector_db_service.query_nearest_points = _pass_vectors()
    try:
        with (
            deadline_mod.deadline_after(50.0),
            patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
            patch.object(access_status, "read_apps", AsyncMock(side_effect=blocked_read_apps_on_first_chunk)),
            patch.object(asyncio, "wait", side_effect=_wait_first_chunk_timeout),
        ):
            first_raced = await settle(service.search_with_filters(
                queries=["how do I roll back"], user_id="u1", org_id="o1",
                filter_groups={"projectApps": ["app1"]},
            ))
        assert first_raced["status"] == Status.SUCCESS.value
        assert first_raced["narrowingIncomplete"] is True
        assert [h["metadata"]["virtualRecordId"] for h in first_raced["searchResults"]] == ["vr1"]
        await settle(notice_cancelled.wait())
        assert mod._BACKGROUND_NOTICE_TASKS or deadline_mod._DETACHED_TIMED_OUT_TASKS
    finally:
        allow_cleanup.set()
        await _drain_detached()
    assert mod._BACKGROUND_NOTICE_TASKS == set()
    assert deadline_mod._DETACHED_TIMED_OUT_TASKS == set()

    # 3. Available notices keep connector scope, demo exclusions, response status/message, and degraded_notice registration.
    now[0] = 100.0
    monkeypatch.setattr(mod, "_notice_timeout", orig_notice_timeout)
    seen_notice_ids: list[list[str]] = []

    async def available_read_apps(_gp: object, ids: list[str]) -> list[dict[str, object]]:
        seen_notice_ids.append(list(ids))
        return [{"id": cid, "name": f"Conn-{cid}", "status": "SYNCING"} for cid in ids]

    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(
            app_ids=frozenset({"app1", "demo1"}),
            scope_connector_ids=frozenset({"app1", "demo1"}),
        ),
    )
    service.graph_provider.get_knowledge_hub_access_v3 = AsyncMock(
        return_value={"gated_app_ids": ["app1", "demo1", "out_of_scope"]},
    )
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(
        return_value={"vr1": "rec1", "vr2": "rec2"},
    )
    available_plan = VectorNarrowing(key="virtualRecordId", values=["vr1", "vr2"], chunks=[["vr1"], ["vr2"]])
    mock_vector_db_service.query_nearest_points = _pass_vectors()

    with (
        degraded_notice.tracking(),
        deadline_mod.deadline_after(15.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=available_plan)),
        patch.object(service, "_excluded_demo_apps", AsyncMock(return_value=frozenset({"demo1"}))),
        patch.object(access_status, "read_apps", AsyncMock(side_effect=available_read_apps)),
    ):
        avail_res = await settle(service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"apps": ["app1", "demo1"], "projectApps": ["app1"]},
        ))
        registered = list(degraded_notice.access_notices())
    assert avail_res["status"] == Status.SUCCESS.value
    assert avail_res["message"] == "Query processed successfully. Relevant records retrieved."
    assert seen_notice_ids and all(ids == ["app1"] for ids in seen_notice_ids)
    expected_notice = [{"code": "connector_syncing", "connectorId": "app1", "connectorName": "Conn-app1", "firstSync": True}]
    assert avail_res["accessNotices"] == expected_notice
    assert registered == expected_notice


async def test_nested_db_timeout_cause_marks_access_budget_timed_out_and_handles_cycles() -> None:
    from app.core.db.errors import DbTimeout

    nested_db_timeout = PermissionVerificationUnavailableError("outer")
    mid = RuntimeError("provider")
    mid.__cause__ = DbTimeout("statement_timeout")
    nested_db_timeout.__cause__ = mid

    with mod._access_budget_scope(fresh=True) as budget:
        assert budget is not None
        mod._mark_access_budget_timed_out(nested_db_timeout)
        assert budget.timed_out is True

    cyclic_a = RuntimeError("a")
    cyclic_b = RuntimeError("b")
    cyclic_a.__cause__ = cyclic_b
    cyclic_b.__cause__ = cyclic_a

    with mod._access_budget_scope(fresh=True) as budget:
        assert budget is not None
        mod._mark_access_budget_timed_out(cyclic_a)
        assert budget.timed_out is False


async def test_wider_retry_timeout_returns_503_when_attempt_zero_has_no_verified_hits(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_NARROW_ACCESS_FALLBACK", "0")
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )
    service.graph_provider.get_records_by_record_ids = AsyncMock(return_value=[dict(_RECORD)])

    # Attempt 0 gets a full denied batch (0 surviving); wider retry (Attempt 1) times out -> 503.
    denied_points = [_point(f"denied-{i}") for i in range(40)]
    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=[[denied_points], [denied_points]])

    check_calls = 0

    async def deny_then_timeout(*_a: object, **_kw: object) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 1:
            return AccessCheck(node_ids=frozenset(), records_by_vrid={})
        raise TimeoutError("wider retry check timed out")

    service.graph_provider.check_access = AsyncMock(side_effect=deny_then_timeout)

    res = await service.search_with_filters(
        queries=["how do I roll back"], user_id="u1", org_id="o1", limit=10,
    )
    assert check_calls == 2
    assert res["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert res["status_code"] == 503

    # When Attempt 0 already has verified hits, a timed-out wider retry preserves Attempt 0's hits.
    check_calls = 0
    partial_points = [_point("vr1"), *(_point(f"denied-{i}") for i in range(39))]
    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=[[partial_points], [partial_points]])

    async def partial_then_timeout(*_a: object, virtual_record_ids=(), **_kw: object) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 1:
            granted = {v: "rec1" for v in virtual_record_ids if v == "vr1"}
            return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)
        raise TimeoutError("wider retry check timed out")

    service.graph_provider.check_access = AsyncMock(side_effect=partial_then_timeout)

    kept = await service.search_with_filters(
        queries=["how do I roll back"], user_id="u1", org_id="o1", limit=10,
    )
    assert check_calls == 2
    assert kept["status"] == Status.SUCCESS.value
    assert [h["metadata"]["virtualRecordId"] for h in kept["searchResults"]] == ["vr1"]


async def test_notice_timeout_stays_bounded_when_access_deadline_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    with mod._access_budget_scope(fresh=True):
        assert mod._notice_timeout() == pytest.approx(mod._NOTICE_LOOKUP_TIMEOUT_SECONDS)

    with deadline_mod.deadline_after(1.0), mod._access_budget_scope(fresh=True):
        assert mod._notice_timeout() == pytest.approx(0.75)

    with mod._access_budget_scope(fresh=True, cap_seconds=0.35):
        assert mod._notice_timeout() == pytest.approx(0.20)
        now[0] += 0.35
        assert mod._notice_timeout() == 0.0


async def test_narrowing_discarded_pass_does_not_publish_check_unavailable_to_shared_turn(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval import degraded_notice
    from app.modules.retrieval.selection_scope import VectorNarrowing
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    plan = VectorNarrowing(key="recordGroupIds", values=["v1", "v2"], chunks=[["c1"], ["c2"]])
    records_by_key = {
        "rec1": dict(_RECORD),
        "rec2": {**_RECORD, "_key": "rec2", "id": "rec2", "virtualRecordId": "vr2"},
    }
    service.graph_provider.get_records_by_record_ids = AsyncMock(
        side_effect=lambda ids, _org: [records_by_key[i] for i in ids if i in records_by_key],
    )
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"})),
    )

    async def chunk_vectors(*_a: object, **_kw: object) -> list[list[SimpleNamespace]]:
        must = (mock_vector_db_service.filter_collection.call_args.kwargs.get("must") or {})
        if must.get("recordGroupIds") == ["c1"]:
            return [[_point("vr1")]]
        p2 = _point("vr2")
        p2.payload["metadata"]["recordId"] = "rec2"
        return [[p2]]

    mock_vector_db_service.query_nearest_points = AsyncMock(side_effect=chunk_vectors)

    check_calls = 0

    async def timeout_on_chunk2(*_a: object, virtual_record_ids=(), **_kw: object) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 2:
            raise TimeoutError("chunk 2 timed out")
        granted = {v: "rec1" for v in virtual_record_ids if v == "vr1"}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    service.graph_provider.check_access = AsyncMock(side_effect=timeout_on_chunk2)
    with (
        degraded_notice.tracking(),
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        kept = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"projectApps": ["app1"]},
        )
        notices_when_kept = degraded_notice.access_notices()

    assert kept["status"] == Status.SUCCESS.value
    assert kept["narrowingIncomplete"] is True
    assert [h["metadata"]["virtualRecordId"] for h in kept["searchResults"]] == ["vr1"]
    assert notices_when_kept == []

    # When a non-timeout 503 is selected as the final result, check_unavailable IS published once.
    check_calls = 0

    async def non_timeout_on_chunk2(*_a: object, virtual_record_ids=(), **_kw: object) -> AccessCheck:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 2:
            raise PermissionVerificationUnavailableError("graph down")
        granted = {v: "rec1" for v in virtual_record_ids if v == "vr1"}
        return AccessCheck(node_ids=frozenset(granted.values()), records_by_vrid=granted)

    service.graph_provider.check_access = AsyncMock(side_effect=non_timeout_on_chunk2)
    with (
        degraded_notice.tracking(),
        deadline_mod.deadline_after(50.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
    ):
        failed = await service.search_with_filters(
            queries=["how do I roll back"], user_id="u1", org_id="o1",
            filter_groups={"projectApps": ["app1"]},
        )
        notices_when_failed = degraded_notice.access_notices()

    assert failed["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert failed["accessNotices"] == [{"code": "check_unavailable"}]
    assert notices_when_failed == [{"code": "check_unavailable"}]


async def test_remembered_record_id_timeout_preserves_budget_for_container_recovery(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "4.0")
    monkeypatch.setenv("SEARCH_NARROW_ACCESS_FALLBACK", "1")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    memo_key = mod.narrow_access_memo.key("o1", "u1", {})
    mod.narrow_access_memo.mark(memo_key)

    vrid_timeouts: list[float | None] = []
    container_timeouts: list[float | None] = []

    async def slow_remembered_vrids(*_a: object, timeout: float | None = None, **_kw: object) -> dict[str, str]:
        vrid_timeouts.append(timeout)
        now[0] += timeout or 0.0
        raise TimeoutError("remembered scope timed out")

    async def fast_containers(*_a: object, timeout: float | None = None, **_kw: object) -> AccessibleContainers:
        container_timeouts.append(timeout)
        return AccessibleContainers(app_ids=frozenset({"app1"}))

    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=slow_remembered_vrids)
    service.graph_provider.get_accessible_containers = AsyncMock(side_effect=fast_containers)
    service.graph_provider.check_access = AsyncMock(
        return_value=AccessCheck(node_ids=frozenset({"rec1"}), records_by_vrid={"vr1": "rec1"}),
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point("vr1")]])

    try:
        res = await _search(service)
    finally:
        mod.narrow_access_memo.forget(memo_key)

    assert res["status"] == Status.SUCCESS.value
    assert [h["metadata"]["virtualRecordId"] for h in res["searchResults"]] == ["vr1"]
    assert vrid_timeouts == [pytest.approx(2.0)]
    assert container_timeouts == [pytest.approx(2.0)]


async def test_caused_by_timeout_recognizes_arango_1500_and_neo4j_transaction_timeout() -> None:
    from app.services.graph_db.arango.arango_http_client import ArangoQueryError

    class _FakeNeo4jError(Exception):
        def __init__(self, code: str) -> None:
            super().__init__(code)
            self.code = code

    arango_timeout = PermissionVerificationUnavailableError("outer")
    arango_timeout.__cause__ = ArangoQueryError("aql", 410, '{"errorNum": 1500}')
    assert mod._caused_by_timeout(arango_timeout) is True

    arango_conflict = PermissionVerificationUnavailableError("outer")
    arango_conflict.__cause__ = ArangoQueryError("aql", 409, '{"errorNum": 1200}')
    assert mod._caused_by_timeout(arango_conflict) is False

    neo4j_timeout = PermissionVerificationUnavailableError("outer")
    neo4j_mid = RuntimeError("wrapper")
    neo4j_mid.__cause__ = _FakeNeo4jError("Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration")
    neo4j_timeout.__cause__ = neo4j_mid
    assert mod._caused_by_timeout(neo4j_timeout) is True

    neo4j_other = PermissionVerificationUnavailableError("outer")
    neo4j_other.__cause__ = _FakeNeo4jError("Neo.ClientError.Statement.SyntaxError")
    assert mod._caused_by_timeout(neo4j_other) is False


async def test_get_user_cached_forwards_remaining_timeout_through_read_ensure_reread(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import org_context
    from app.services.graph_db.common import transaction_timeout as tx_timeout_mod
    from app.utils import user_lookup

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(tx_timeout_mod, "_monotonic", lambda: now[0])

    events: list[tuple[str, float | None]] = []

    async def get_user_with_timeout(
        user_id: str, *, raise_on_error: bool = False, org_id: str | None = None, timeout: float | None = None,
    ) -> dict[str, str] | None:
        assert user_id == "u1" and raise_on_error is True and org_id == "o1"
        events.append(("read", timeout))
        now[0] += 1.0
        if len(events) == 1:
            return None
        return {"_key": "uk1", "email": "u1@example.com"}

    async def ensure_with_timeout(org_id: str, user_id: str, *, timeout: float | None = None) -> bool:
        assert org_id == "o1" and user_id == "u1"
        events.append(("ensure", timeout))
        now[0] += 1.5
        return True

    service.graph_provider.get_user_by_user_id = get_user_with_timeout
    prev_ensurer = user_lookup.caller_node_ensurer()
    user_lookup.register_caller_node_ensurer(ensure_with_timeout)
    try:
        ctx = org_context.OrgContext(
            org_id="o1", user_id="u1", kind="user", source="test", request_id="req-1",
        )
        with org_context.bind(ctx), mod._access_budget_scope(fresh=True):
            user = await service._get_user_cached("u1", "o1")
    finally:
        if prev_ensurer is None:
            user_lookup._ensurer.pop("caller_node", None)
        else:
            user_lookup.register_caller_node_ensurer(prev_ensurer)

    assert user == {"_key": "uk1", "email": "u1@example.com"}
    assert [step for step, _ in events] == ["read", "ensure", "read"]
    assert [t for _, t in events] == [pytest.approx(5.0), pytest.approx(4.0), pytest.approx(2.5)]


async def test_post_vector_timeout_draws_from_one_shared_allowance_across_serial_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "4.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    with deadline_mod.deadline_after(20.0), mod._access_budget_scope(fresh=True) as budget:
        assert budget is not None
        # Spend the entire 4.0s primary access budget before post-vector checks begin.
        now[0] += 4.0
        with mod._access_timeout_as_unavailable(charge_post_vector=True):
            first = budget.post_vector_timeout()
            assert first == pytest.approx(1.0)  # min(2.0, 4.0 * 0.25)
            now[0] += 0.6  # Charged: spent inside post-vector check 1.

        # Time spent awaiting a retry's vector search is NOT deducted from post_vector_remaining.
        now[0] += 3.0
        with mod._access_timeout_as_unavailable(charge_post_vector=True):
            second = budget.post_vector_timeout()
            assert second == pytest.approx(0.4)
            now[0] += 0.4  # Exhausts the remaining shared allowance.

        # Once the single shared allowance is exhausted, subsequent serial calls get 0.0, not a fresh floor.
        assert budget.post_vector_timeout() == 0.0


async def test_resolve_selection_forwards_remaining_deadline_to_check_access(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval import selection_scope as sel_mod
    from app.services.graph_db.common import transaction_timeout as tx_timeout_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    sel_mod._memo.clear()
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(tx_timeout_mod, "_monotonic", lambda: now[0])

    seen_check_timeouts: list[float | None] = []

    async def check_with_timeout(*_a: object, timeout: float | None = None, **_kw: object) -> AccessCheck:
        seen_check_timeouts.append(timeout)
        return AccessCheck(node_ids=frozenset({"rg-timeout-test"}))

    service.graph_provider.check_access = AsyncMock(side_effect=check_with_timeout)
    service.graph_provider.get_selection_nodes = AsyncMock(
        return_value={"groups": [{"id": "rg-timeout-test", "connectorId": "app1"}], "records": []},
    )
    service.graph_provider.check_apps_vector_membership_ready = AsyncMock(return_value=set())

    try:
        with mod._access_budget_scope(fresh=True):
            resolved = await service._resolve_selection(
                "u1", "o1", {}, {"recordGroups": ["rg-timeout-test"]},
            )
        assert isinstance(resolved, tuple)
        assert seen_check_timeouts == [pytest.approx(5.0)]
    finally:
        sel_mod._memo.clear()


async def test_get_caller_user_checks_expiry_before_early_return_and_keeps_untimed_direct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.graph_db.common import transaction_timeout as tx_timeout_mod
    from app.utils.user_lookup import get_caller_user

    now = [100.0]
    monkeypatch.setattr(tx_timeout_mod, "_monotonic", lambda: now[0])

    async def slow_but_returning_user(
        user_id: str, *, raise_on_error: bool = False, org_id: str | None = None,
    ) -> dict[str, str]:
        now[0] += 3.0  # Exceeds the 2.0s deadline before returning.
        return {"_key": "uk1", "userId": user_id}

    graph = MagicMock()
    graph.get_user_by_user_id = slow_but_returning_user

    # Untimed call stays direct and returns immediately.
    assert await get_caller_user(graph, "u1", raise_on_error=True, org_id="o1") == {"_key": "uk1", "userId": "u1"}

    # Timed call enforces expiry even when the provider returns a user on the first read.
    with pytest.raises(TimeoutError):
        await get_caller_user(graph, "u1", raise_on_error=True, org_id="o1", timeout=2.0)


async def test_excluded_demo_apps_timeout_returns_permission_check_unavailable(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def hung_demo_exclusions(*_args: object, **_kwargs: object) -> frozenset[str]:
        started.set()
        await blocked.wait()
        return frozenset()

    try:
        with (
            patch.object(mod, "excluded_demo_connector_ids", side_effect=hung_demo_exclusions),
            _trigger_access_timeout_after(started, max_timeout=5.0),
        ):
            res = await settle(_search(service))
    finally:
        blocked.set()
        if mod._BACKGROUND_ACCESS_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_ACCESS_TASKS), return_exceptions=True))

    assert started.is_set()
    assert res["status_code"] == 503
    assert res["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    mock_vector_db_service.query_nearest_points.assert_not_awaited()


async def test_published_hits_bounds_scope_overlay_check_and_fails_closed_on_timeout(
    service: RetrievalService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.harness.knowledge import scope_overlay
    from app.modules.retrieval.selection_scope import SelectionScope

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "4.0")
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def hung_within_scopes(*_args: object, **_kwargs: object) -> set[str]:
        started.set()
        await blocked.wait()
        return {"r1"}

    try:
        with (
            patch.object(scope_overlay, "within_scopes_by_place", side_effect=hung_within_scopes),
            mod._access_budget_scope(fresh=True),
            _trigger_access_timeout_after(started, max_timeout=4.0),
        ):
            with pytest.raises(PermissionVerificationUnavailableError) as exc_info:
                await settle(service._published_hits(
                    [{"metadata": {"virtualRecordId": "vr1"}}],
                    {"vr1": "r1"},
                    {"vr1": MagicMock()},
                    [SelectionScope(app_ids=frozenset({"app1"}))],
                    "o1",
                ))
    finally:
        blocked.set()
        if mod._BACKGROUND_ACCESS_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_ACCESS_TASKS), return_exceptions=True))

    assert started.is_set()
    assert isinstance(exc_info.value.__cause__, TimeoutError)


async def test_slow_location_enrichment_does_not_delay_verified_hits(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"}))
    )
    service.graph_provider.check_access = AsyncMock(
        return_value=AccessCheck(records_by_vrid={"vr1": "rec1"})
    )
    service.graph_provider.get_records_by_record_ids = AsyncMock(
        return_value=[dict(_RECORD)]
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(
        return_value=[[_point("vr1")]]
    )

    started = asyncio.Event()
    blocked = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def hung_locations(*_args: object, **_kwargs: object) -> dict[str, str]:
        started.set()
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            await allow_cleanup.wait()
            raise
        return {"rec1": "Drive -> Secret"}

    try:
        with (
            patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", side_effect=hung_locations),
            patch.object(mod, "connection_bound_scope", AsyncMock(return_value=None)),
            _trigger_access_timeout_after(started, max_timeout=mod._NOTICE_LOOKUP_TIMEOUT_SECONDS),
        ):
            res = await settle(_search(service))
    finally:
        blocked.set()
        allow_cleanup.set()
        if mod._BACKGROUND_NOTICE_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_NOTICE_TASKS), return_exceptions=True))

    assert started.is_set()
    assert res["status_code"] == 200
    assert len(res["searchResults"]) == 1
    assert "location" not in res["virtual_to_record_map"]["vr1"]

    # Control: when the resolver completes in time, the trail appears on virtual_to_record_map["vr1"].
    with (
        patch(
            "app.agents.actions.knowledge_graph.location.resolve_ancestor_locations",
            AsyncMock(return_value={"rec1": "Drive -> Eng"}),
        ),
        patch.object(mod, "connection_bound_scope", AsyncMock(return_value=None)),
    ):
        ok_res = await settle(_search(service))
    assert ok_res["status_code"] == 200
    assert ok_res["virtual_to_record_map"]["vr1"]["location"] == "Drive -> Eng"


async def test_require_post_vector_access_exhausted_marks_issued_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval import search_trace
    from app.utils import request_deadline as deadline_mod

    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "4.0")
    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    with search_trace.recording() as trace, deadline_mod.deadline_after(10.0), mod._access_budget_scope(fresh=True) as budget:
        assert budget is not None
        budget.post_vector_remaining = 0.0
        with pytest.raises(PermissionVerificationUnavailableError):
            mod._require_post_vector_access({"vr1"}, AsyncMock(), via="check", form="vrid")

    assert len(trace.calls) == 1
    assert len(trace.calls[0].checks) == 1
    outcome = trace.calls[0].checks[0]
    assert outcome.unavailable is True
    assert outcome.issued is False


async def test_narrowing_pass_remaining_leaves_response_reserve_before_request_deadline(
    service: RetrievalService, mock_vector_db_service, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.selection_scope import VectorNarrowing
    from app.utils import request_deadline as deadline_mod

    plan = VectorNarrowing(key="recordGroupIds", values=["v1", "v2"], chunks=[["c1"], ["c2"]])
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app1"}))
    )
    service.graph_provider.check_access = AsyncMock(
        return_value=AccessCheck(records_by_vrid={"vr1": "rec1"})
    )
    service.graph_provider.get_records_by_record_ids = AsyncMock(return_value=[dict(_RECORD)])
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point("vr1")]])

    now = [100.0]
    fake_time = SimpleNamespace(monotonic=lambda: now[0], time=mod.time.time)
    monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(deadline_mod, "time", fake_time)

    seen_caps: list[float | None] = []
    real_scope = mod._access_budget_scope

    @contextlib.contextmanager
    def record_cap(*, fresh: bool = False, cap_seconds: float | None = None) -> Iterator[object]:
        if cap_seconds is not None:
            seen_caps.append(cap_seconds)
        with real_scope(fresh=fresh, cap_seconds=cap_seconds) as b:
            yield b

    with (
        deadline_mod.deadline_after(20.0),
        patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)),
        patch.object(mod, "_access_budget_scope", side_effect=record_cap),
    ):
        res = await settle(service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["app1"]},
        ))

    assert res["status_code"] == 200
    assert seen_caps
    # 20.0s request deadline (< 30s narrowing window) leaves min(_RESPONSE_RESERVE_SECONDS=1.0, 20.0 * 0.25=5.0) = 1.0s reserve -> 19.0s pass cap.
    assert seen_caps[0] == pytest.approx(19.0)


async def test_accessible_connector_names_bounds_lookup_and_falls_back_to_wider_fanout(
    service: RetrievalService,
) -> None:
    from app.utils import request_deadline as deadline_mod

    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def hung_connector_types(user_id: str, org_id: str) -> list[str]:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return ["SLACK"]

    service.collection_registry.strategy = SimpleNamespace(
        read_narrowing_axes=frozenset({mod.ContextAxis.CONNECTOR_NAME}),
    )
    service.graph_provider.get_accessible_connector_types = hung_connector_types
    try:
        with (
            deadline_mod.deadline_after(15.0),
            _trigger_access_timeout_after(started, max_timeout=mod._NOTICE_LOOKUP_TIMEOUT_SECONDS),
        ):
            names = await settle(service._accessible_connector_names("u1", "o1"))
        assert names is None
        assert started.is_set()
        await settle(cancelled.wait())
    finally:
        release.set()
        if mod._BACKGROUND_NOTICE_TASKS:
            await settle(asyncio.gather(*list(mod._BACKGROUND_NOTICE_TASKS), return_exceptions=True))


async def test_row_scope_exception_marks_budget_timed_out_for_non_pvu_timeout(
    service: RetrievalService, mock_vector_db_service,
) -> None:
    service.graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(fallback_reason="test")
    )
    service.graph_provider.get_accessible_virtual_record_ids = AsyncMock(
        return_value={"vr1": "rec1"}
    )
    service.graph_provider.check_access = AsyncMock(
        return_value=AccessCheck(records_by_vrid={"vr1": "rec1"})
    )
    mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[_point("vr1")]])

    # Raw TimeoutError from _published_hits (not wrapped in PermissionVerificationUnavailableError)
    # still marks the access budget timed out and returns PERMISSION_CHECK_UNAVAILABLE.
    with (
        mod._access_budget_scope(fresh=True) as timeout_budget,
        patch.object(service, "_published_hits", AsyncMock(side_effect=TimeoutError("scope timed out"))),
    ):
        res_timeout = await settle(_search(service))
    assert res_timeout["status_code"] == 503
    assert res_timeout["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert timeout_budget is not None and timeout_budget.timed_out is True

    # Non-timeout exception returns PERMISSION_CHECK_UNAVAILABLE without marking timed_out.
    with (
        mod._access_budget_scope(fresh=True) as other_budget,
        patch.object(service, "_published_hits", AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        res_err = await settle(_search(service))
    assert res_err["status_code"] == 503
    assert res_err["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert other_budget is not None and other_budget.timed_out is False
