"""The writers of the gate's off state (``app_visibility``): the toggle's admin-off marker, the setting's route, the sign-in that clears
revoked credentials, and the default of a new connector. Every change of the gate's inputs drops the caches keyed on the connector."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.core.constants import ConnectorStateKeys
from app.services.graph_db.common.app_visibility import (
    ADMIN_OFF_AT,
    CONFIG_SAVE_OFF_AT,
    CREDENTIALS_REVOKED_AT,
    RECORDS_WHEN_OFF,
)
from app.services.graph_db.conditions import EQ, IS_TRUE, NOT_TRUE, Cond
from tests.unit.connectors.api.test_router_toggle_desired_state import (
    _BETA_PATCH,
    _CONFIG_PATCH,
    _EVICT_PATCH,
    _FILTERS_PATCH,
    _INIT_PATCH,
    _api_view,
    _graph,
    _instance,
    _request,
    _toggle,
)

_NOTIFY = "app.connectors.api.router.notify_connector_permissions_changed"


async def _toggle_notified(body: dict[str, Any], **instance: object) -> tuple[dict[str, Any], MagicMock, AsyncMock]:
    with patch(_NOTIFY, new_callable=AsyncMock) as notify:
        result, request, _ = await _toggle(body, **instance)
    return result, request, notify


def _written(request: MagicMock) -> dict[str, Any]:
    return request.app.state.connector_registry.update_connector_instance.await_args.kwargs["updates"]


def _conditions(request: MagicMock) -> list:
    return request.app.state.connector_registry.update_connector_instance.await_args.kwargs.get("conditions", [])


@pytest.mark.asyncio
async def test_an_admin_turning_sync_off_marks_the_off_as_theirs_and_drops_the_caches() -> None:
    result, request, notify = await _toggle_notified({"type": "sync", "enabled": False}, isActive=True)
    assert result["changed"] is True
    assert isinstance(_written(request)[ADMIN_OFF_AT], int)
    notify.assert_awaited_once_with("c1", "o1")


async def _toggle_traced(
    body: dict[str, Any], *, publish_fails: bool = False, clear_fails: bool = False, record_fails: bool = False,
    cached: bool = False, **instance: object,
) -> tuple[list[tuple[str, Any]], Any]:
    """The toggle with its writes, its event and its cache drops in the order they happened. Answers the trace and the
    toggle's answer (or the HTTPException it raised)."""
    from app.connectors.api.router import toggle_connector_instance

    trace: list[tuple[str, Any]] = []
    stored = _instance(**instance)
    request, graph = _request(body), _graph(stored)
    registry = request.app.state.connector_registry
    registry.get_connector_instance = AsyncMock(return_value=_api_view(stored))
    if cached:  # a connector built earlier, which a turn-on would reuse without a connection test
        request.app.container.connectors_map = {"c1": MagicMock()}

    async def write(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        trace.append(("write", kwargs))
        if clear_fails and ADMIN_OFF_AT in kwargs["updates"] and "isActive" not in kwargs["updates"]:
            raise ConnectionError("store blip")
        if record_fails and ConnectorStateKeys.HANDED_OFF_SEQ in kwargs["updates"]:
            raise ConnectionError("store blip")
        return {"updatedAtTimestamp": 1000}

    async def publish(**kwargs: Any) -> None:  # noqa: ANN401
        trace.append(("publish", kwargs["message"]["eventType"]))
        if publish_fails:
            raise ConnectionError("broker blip")

    async def notify(*args: Any) -> None:  # noqa: ANN401
        trace.append(("notify", args))

    registry.update_connector_instance = AsyncMock(side_effect=write)
    request.app.container.messaging_producer.send_message = AsyncMock(side_effect=publish)
    graph.update_node_fields_if_match = AsyncMock(side_effect=lambda *a, **_k: trace.append(("revert", a[2])) or True)
    with patch(_BETA_PATCH, new_callable=AsyncMock), patch(_EVICT_PATCH, new_callable=AsyncMock), \
         patch(_CONFIG_PATCH, return_value=AsyncMock()), patch(_FILTERS_PATCH, new_callable=AsyncMock), \
         patch(_INIT_PATCH, new_callable=AsyncMock), patch(_NOTIFY, new=notify):
        try:
            answer: Any = await toggle_connector_instance("c1", request, graph_provider=graph)
        except HTTPException as refused:
            answer = refused
    return trace, answer


def _marker_writes(trace: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    return [kw for step, kw in trace if step == "write" and (ADMIN_OFF_AT in kw["updates"] or CONFIG_SAVE_OFF_AT in kw["updates"])]


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [ADMIN_OFF_AT, CONFIG_SAVE_OFF_AT])
async def test_turning_sync_on_publishes_app_enabled_before_it_clears_the_marker(marker: str) -> None:
    """Records come back only once the sync's handoff is published: the flip keeps the marker, then the clear (only while this
    on is the connector's last toggle) and the cache drop follow the event."""
    trace, answer = await _toggle_traced({"type": "sync", "enabled": True}, isActive=False, **{marker: 5})
    assert answer["changed"] is True
    steps = [step for step, _ in trace]
    assert steps == ["write", "publish", "write", "write", "notify"], steps
    flip, handoff, clear = trace[0][1], trace[2][1], trace[3][1]
    assert flip["updates"]["isActive"] is True
    assert ADMIN_OFF_AT not in flip["updates"] and CONFIG_SAVE_OFF_AT not in flip["updates"]
    kept_on = [Cond(ConnectorStateKeys.TOGGLE_SEQ, EQ, 7), Cond("isActive", IS_TRUE)]
    assert (handoff["updates"], handoff["conditions"]) == ({ConnectorStateKeys.HANDED_OFF_SEQ: 7}, kept_on)
    assert (clear["updates"], clear["conditions"]) == ({ADMIN_OFF_AT: None, CONFIG_SAVE_OFF_AT: None}, kept_on)


@pytest.mark.asyncio
async def test_an_on_that_read_no_marker_still_clears_one_written_while_it_started_the_connector() -> None:
    """The on read the connector with no marker; an admin's off of the still-off connector marked it while the on waited to
    start it. The on's clear runs anyway, under the same conditions, so the connector it turned on is not left hidden."""
    trace, answer = await _toggle_traced({"type": "sync", "enabled": True}, isActive=False)
    assert answer["changed"] is True
    assert [step for step, _ in trace] == ["write", "publish", "write", "write", "notify"]
    assert trace[3][1]["updates"] == {ADMIN_OFF_AT: None, CONFIG_SAVE_OFF_AT: None}
    assert trace[3][1]["conditions"] == [Cond(ConnectorStateKeys.TOGGLE_SEQ, EQ, 7), Cond("isActive", IS_TRUE)]


@pytest.mark.asyncio
async def test_a_failed_app_enabled_publish_keeps_the_records_hidden() -> None:
    """The handoff failed: the marker was never cleared and no cache was dropped, so nothing could read the records."""
    trace, answer = await _toggle_traced({"type": "sync", "enabled": True}, publish_fails=True, isActive=False, adminOffAt=5)
    assert isinstance(answer, HTTPException) and answer.status_code == 500
    assert _marker_writes(trace) == []
    assert not [step for step, _ in trace if step == "notify"]


@pytest.mark.asyncio
async def test_a_failed_clear_after_the_publish_answers_an_error_and_a_retried_on_clears_it() -> None:
    """The connector is on but its records are still hidden: the toggle says so (500), and the admin's retry, which finds the
    connector already on, clears the marker without a second event. Not refused by the lock the new sync holds."""
    trace, answer = await _toggle_traced({"type": "sync", "enabled": True}, clear_fails=True, isActive=False, adminOffAt=5)
    assert isinstance(answer, HTTPException) and answer.status_code == 500
    assert "on" in answer.detail.lower()
    assert not [step for step, _ in trace if step == "notify"]

    assert [step for step, _ in trace][:4] == ["write", "publish", "write", "write"]   # the handoff was recorded

    trace, answer = await _toggle_traced(
        {"type": "sync", "enabled": True}, isActive=True, isLocked=True, adminOffAt=5, toggleSeq=7, handedOffSeq=7,
    )
    assert answer["changed"] is False
    assert [step for step, _ in trace] == ["write", "notify"]
    assert trace[0][1]["updates"] == {ADMIN_OFF_AT: None, CONFIG_SAVE_OFF_AT: None}
    assert trace[0][1]["conditions"] == [
        Cond(ConnectorStateKeys.TOGGLE_SEQ, EQ, 7), Cond(ConnectorStateKeys.HANDED_OFF_SEQ, EQ, 7), Cond("isActive", IS_TRUE),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("handed_off", [None, 6])
async def test_an_on_retried_while_the_first_ons_publish_is_still_out_leaves_the_marker(handed_off: int | None) -> None:
    """The first on flipped the connector (toggle 7) and is still publishing its appEnabled; a second on finds it on with its
    marker. The handoff of toggle 7 is not recorded, so the retry writes nothing: the records stay hidden, and if the first
    publish fails its revert (matched on the flip's write) still turns the connector off with the marker it had."""
    trace, answer = await _toggle_traced(
        {"type": "sync", "enabled": True}, isActive=True, adminOffAt=5, toggleSeq=7, handedOffSeq=handed_off,
    )
    assert answer["changed"] is False
    assert trace == []


@pytest.mark.asyncio
async def test_a_failed_handoff_record_still_clears_the_marker_of_the_on_that_published() -> None:
    """The appEnabled went out, but recording the handoff failed. This request knows its handoff finished, so it still clears,
    under the same conditions: the record is only what a later retry needs, and a cleared marker needs no retry."""
    trace, answer = await _toggle_traced({"type": "sync", "enabled": True}, record_fails=True, isActive=False, adminOffAt=5)
    assert answer["changed"] is True
    assert [step for step, _ in trace] == ["write", "publish", "write", "write", "notify"]
    clear = trace[3][1]
    assert (clear["updates"], clear["conditions"]) == (
        {ADMIN_OFF_AT: None, CONFIG_SAVE_OFF_AT: None}, [Cond(ConnectorStateKeys.TOGGLE_SEQ, EQ, 7), Cond("isActive", IS_TRUE)],
    )


@pytest.mark.asyncio
async def test_a_failed_handoff_record_and_clear_answers_a_500_that_is_not_retried() -> None:
    """Neither the handoff record nor the clear landed: a retried on could not tell this handoff from one still being
    published, so the answer says to turn the connector off and on again, and stays a 500 even for a store outage."""
    trace, answer = await _toggle_traced(
        {"type": "sync", "enabled": True}, record_fails=True, clear_fails=True, isActive=False, adminOffAt=5,
    )
    assert isinstance(answer, HTTPException) and answer.status_code == 500
    assert answer.retry_safe is False and "off and on" in answer.detail
    assert not [step for step, _ in trace if step == "notify"]


class _StoredConnector:
    """One stored connector that two toggles share: the registry's and the graph's writes apply their conditions to it, so
    one toggle sees what the other wrote."""

    def __init__(self, **fields: object) -> None:
        self.doc = _instance(**fields)

    def wire(self, request: MagicMock, graph: AsyncMock) -> None:
        from app.services.graph_db.conditions import holds

        async def get_document(key: str, collection: str, *_a: object, **_k: object) -> dict[str, Any]:
            return dict(self.doc) if collection == "apps" else {"_key": "o1", "accountType": "free"}

        async def increment(*_a: object, **_k: object) -> int:
            self.doc[ConnectorStateKeys.TOGGLE_SEQ] = (self.doc.get(ConnectorStateKeys.TOGGLE_SEQ) or 0) + 1
            return self.doc[ConnectorStateKeys.TOGGLE_SEQ]

        async def update(**kw: Any) -> dict[str, Any] | None:  # noqa: ANN401
            if not all(holds(c, self.doc) for c in kw.get("conditions") or []):
                return None
            self.doc.update(kw["updates"])
            return dict(self.doc)

        async def update_if_match(key: str, collection: str, updates: dict, expected: dict, *_a: object, **_k: object) -> bool:
            if any(self.doc.get(f) != v for f, v in expected.items()):
                return False
            self.doc.update(updates)
            return True

        graph.get_document = AsyncMock(side_effect=get_document)
        graph.increment_node_field = AsyncMock(side_effect=increment)
        graph.update_node_fields_if_match = AsyncMock(side_effect=update_if_match)
        registry = request.app.state.connector_registry
        registry.get_connector_instance = AsyncMock(side_effect=lambda **_k: _api_view(dict(self.doc)))
        registry.update_connector_instance = AsyncMock(side_effect=update)

    async def toggle(self, enabled: bool, publish: Any = None) -> Any:  # noqa: ANN401
        from app.connectors.api.router import toggle_connector_instance

        request, graph = _request({"type": "sync", "enabled": enabled}), _graph()
        self.wire(request, graph)
        request.app.container.messaging_producer.send_message = AsyncMock(side_effect=publish)
        with patch(_BETA_PATCH, new_callable=AsyncMock), patch(_EVICT_PATCH, new_callable=AsyncMock), \
             patch(_CONFIG_PATCH, return_value=AsyncMock()), patch(_FILTERS_PATCH, new_callable=AsyncMock), \
             patch(_INIT_PATCH, new_callable=AsyncMock), patch(_NOTIFY, new_callable=AsyncMock), \
             patch("app.connectors.api.router._send_revert_disabled", new_callable=AsyncMock):
            try:
                return await toggle_connector_instance("c1", request, graph_provider=graph)
            except HTTPException as refused:
                return refused


@pytest.mark.asyncio
async def test_an_on_retried_while_the_first_publish_is_out_then_fails_leaves_the_connector_off_and_hidden() -> None:
    """The first on flips the connector and holds its appEnabled publish; a retried on arrives meanwhile and finds it on with
    its marker; then the publish fails. The retry cleared nothing, so the revert still matches the flip, and the connector
    ends off with the admin's marker: its records were never shown."""
    connector = _StoredConnector(isActive=False, adminOffAt=5, toggleSeq=6, handedOffSeq=6)
    publishing, fail = asyncio.Event(), asyncio.Event()

    async def held_then_failed(**_k: Any) -> None:  # noqa: ANN401
        publishing.set()
        await fail.wait()
        raise ConnectionError("broker blip")

    first = asyncio.create_task(connector.toggle(True, held_then_failed))
    await asyncio.wait_for(publishing.wait(), 5)
    retried = await connector.toggle(True)
    assert retried["changed"] is False
    assert connector.doc["isActive"] is True and connector.doc[ADMIN_OFF_AT] == 5
    fail.set()
    answer = await asyncio.wait_for(first, 5)
    assert isinstance(answer, HTTPException) and answer.status_code == 500
    assert connector.doc["isActive"] is False and connector.doc[ADMIN_OFF_AT] == 5


@pytest.mark.asyncio
async def test_a_reverted_off_keeps_the_restored_ons_handoff_so_a_retried_on_still_clears_its_marker() -> None:
    """An on handed off (toggle 7) but its clear failed. An off then fails to publish and is reverted under toggle 9. The on it
    restores is still handed off, so the admin's retried on clears the marker instead of answering success with the records
    still hidden."""
    connector = _StoredConnector(isActive=True, adminOffAt=5, toggleSeq=7, handedOffSeq=7)

    async def broker_down(**_k: Any) -> None:  # noqa: ANN401
        raise ConnectionError("broker blip")

    answer = await connector.toggle(False, broker_down)
    assert isinstance(answer, HTTPException) and answer.status_code == 500
    assert connector.doc["isActive"] is True and connector.doc[ADMIN_OFF_AT] == 5
    assert connector.doc[ConnectorStateKeys.TOGGLE_SEQ] == 9
    assert connector.doc[ConnectorStateKeys.HANDED_OFF_SEQ] == 9

    retried = await connector.toggle(True)
    assert retried["changed"] is False
    assert connector.doc[ADMIN_OFF_AT] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("handed_off", [None, 6])
async def test_a_reverted_off_of_an_on_that_never_handed_off_records_no_handoff(handed_off: int | None) -> None:
    connector = _StoredConnector(isActive=True, adminOffAt=5, toggleSeq=7, handedOffSeq=handed_off)

    async def broker_down(**_k: Any) -> None:  # noqa: ANN401
        raise ConnectionError("broker blip")

    await connector.toggle(False, broker_down)
    assert connector.doc[ConnectorStateKeys.TOGGLE_SEQ] == 9
    assert connector.doc[ConnectorStateKeys.HANDED_OFF_SEQ] == handed_off
    await connector.toggle(True)
    assert connector.doc[ADMIN_OFF_AT] == 5


@pytest.mark.asyncio
async def test_a_reverted_off_records_no_handoff_when_another_toggle_landed_after_its_read() -> None:
    """The off read the connector as an on handed off at toggle 5, but took number 7: toggle 6 landed in between, so what it
    read is not the state its revert restores. The revert keeps the new number and records no handoff."""
    trace, _ = await _toggle_traced(
        {"type": "sync", "enabled": False}, publish_fails=True, isActive=True, adminOffAt=5, toggleSeq=5, handedOffSeq=5,
    )
    reverted = next(updates for step, updates in trace if step == "revert")
    assert reverted[ConnectorStateKeys.TOGGLE_SEQ] == 8 and ConnectorStateKeys.HANDED_OFF_SEQ not in reverted


@pytest.mark.asyncio
async def test_an_off_for_a_configuration_save_writes_its_own_marker_not_the_admins() -> None:
    """The save's off keeps the records readable for a while, and is an off like any other once that ends (the gate's
    CONFIG_SAVE_GRACE_MS), so an abandoned save does not keep them readable for ever."""
    _, request, notify = await _toggle_notified({"type": "sync", "enabled": False, "forConfigSave": True}, isActive=True)
    written = _written(request)
    assert ADMIN_OFF_AT not in written
    assert isinstance(written[CONFIG_SAVE_OFF_AT], int)
    notify.assert_awaited_once_with("c1", "o1")


@pytest.mark.asyncio
async def test_a_failed_configuration_save_off_puts_back_the_marker_it_replaced() -> None:
    trace, answer = await _toggle_traced(
        {"type": "sync", "enabled": False, "forConfigSave": True}, publish_fails=True, isActive=True,
    )
    assert isinstance(answer, HTTPException)
    assert CONFIG_SAVE_OFF_AT in trace[0][1]["updates"]
    reverted = [kw for step, kw in trace if step == "revert"]
    assert reverted and reverted[0][CONFIG_SAVE_OFF_AT] is None and reverted[0]["isActive"] is True


@pytest.mark.asyncio
async def test_an_admin_off_of_a_connector_already_off_for_another_reason_marks_it_without_an_event() -> None:
    result, request, notify = await _toggle_notified({"type": "sync", "enabled": False}, isActive=False)
    assert result["changed"] is False
    assert set(_written(request)) == {ADMIN_OFF_AT, "updatedBy"}
    assert _conditions(request) == [Cond("isActive", NOT_TRUE)]            # only while it is still off
    request.app.container.messaging_producer.send_message.assert_not_awaited()
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_agent_toggle_leaves_the_marker_alone() -> None:
    _, request, notify = await _toggle_notified({"type": "agent", "enabled": False}, isAgentActive=True)
    assert ADMIN_OFF_AT not in _written(request)
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_event_reverts_the_marker_with_the_state() -> None:
    from app.connectors.api.router import _revert_toggle

    graph = AsyncMock()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    await _revert_toggle(graph, "c1", {"isActive": True, ADMIN_OFF_AT: None}, "isActive", {ADMIN_OFF_AT: 9},
                         previous=True, written_at=1, logger=logging.getLogger("t"))
    reverted = graph.update_node_fields_if_match.await_args.args[2]
    assert reverted["isActive"] is True and reverted[ADMIN_OFF_AT] is None


def _setting_request(body: object, **instance: object) -> MagicMock:
    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    req.json = AsyncMock(return_value=body)
    req.app.container.logger.return_value = logging.getLogger("t")
    registry = AsyncMock()
    registry.get_connector_instance = AsyncMock(return_value={"_key": "c1", "type": "Drive", "scope": "team", "createdBy": "u1", **instance})
    registry.update_connector_instance = AsyncMock(side_effect=lambda **k: {"_key": "c1", **k["updates"]})
    req.app.state.connector_registry = registry
    return req


async def _set(body: object, *, admin: bool = True, **instance: object) -> tuple[dict[str, Any], MagicMock, AsyncMock]:
    from app.connectors.api.router import update_connector_records_when_off

    req = _setting_request(body, **instance)
    with patch(_NOTIFY, new_callable=AsyncMock) as notify, \
         patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock), \
         patch("app.connectors.api.router.is_request_admin", return_value=admin), \
         patch("app.connectors.api.router.current_org_id", return_value="o1"):
        result = await update_connector_records_when_off("c1", req)
    return result, req, notify


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["keep", "hide"])
async def test_the_setting_is_stored_and_drops_the_caches(value: str) -> None:
    result, req, notify = await _set({RECORDS_WHEN_OFF: value})
    assert result["connector"][RECORDS_WHEN_OFF] == value
    assert req.app.state.connector_registry.update_connector_instance.await_args.kwargs["updates"][RECORDS_WHEN_OFF] == value
    notify.assert_awaited_once_with("c1", "o1")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {RECORDS_WHEN_OFF: "HIDE"}, {RECORDS_WHEN_OFF: None}, {RECORDS_WHEN_OFF: True}])
async def test_a_value_the_gate_does_not_know_is_refused(body: dict) -> None:
    with pytest.raises(HTTPException) as caught:
        await _set(body)
    assert caught.value.status_code == 400


@pytest.mark.asyncio
async def test_a_member_cannot_change_a_team_connector() -> None:
    with pytest.raises(HTTPException) as caught:
        await _set({RECORDS_WHEN_OFF: "keep"}, admin=False, createdBy="someone")
    assert caught.value.status_code == 403


_REFRESH = "app.connectors.core.base.token_service.token_refresh_service"


class _StoredApp:
    """One stored app with the conditional writes a store makes (``conditions.holds`` is their reference); ``fail`` names the
    methods that raise, as a store refusing that write while reads still work."""

    def __init__(self, fail: tuple[str, ...] = ()) -> None:
        self.doc: dict[str, Any] = {"_key": "c1", "orgId": "o1", "authType": "OAUTH", "isActive": True, "isAuthenticated": True}
        self.fail, self.calls = fail, []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise ConnectionError("store blip")

    async def get_document(self, key: str, collection: str, *_a: object, **_k: object) -> dict[str, Any]:
        self._call("get_document")
        return dict(self.doc)

    async def update_node(self, key: str, collection: str, updates: dict[str, Any], *_a: object, **_k: object) -> bool:
        self._call("update_node")
        self.doc.update(updates)
        return True

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict, expected: dict, *_a: object, unset: tuple = (), **_k: object,
    ) -> bool:
        self._call("update_node_fields_if_match")
        if any(self.doc.get(f) != v for f, v in expected.items()):
            return False
        self.doc.update(updates)
        for field in unset:
            self.doc.pop(field, None)
        return True

    async def update_node_fields_if(
        self, key: str, collection: str, updates: dict, conditions: list, *_a: object, unset: tuple = (), **_k: object,
    ) -> bool:
        from app.services.graph_db.conditions import holds

        self._call("update_node_fields_if")
        if not all(holds(c, self.doc) for c in conditions):
            return False
        self.doc.update(updates)
        for field in unset:
            self.doc.pop(field, None)
        return True


def _refresh_service(graph: object) -> MagicMock:
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )

    service = TokenRefreshService.__new__(TokenRefreshService)
    service.logger = logging.getLogger("t")
    service.graph_provider = graph
    service._send_app_disabled_event = AsyncMock(return_value=False)   # the direct write: isActive goes with the switch-off
    service._notify_switched_off = AsyncMock(return_value=False)
    service._is_connector_authenticated = AsyncMock(return_value=True)  # it holds a refresh token
    service._refresh_tasks, service._scheduled_at, service._switch_off_tasks = {}, {}, set()
    service._cancelled_timers = set()
    service._marks_to_take_back, service._told_switched_off = {}, {}
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", [None, 7])
async def test_token_refresh_giving_up_marks_the_revoked_time_then_switches_off(earlier: int | None) -> None:
    """The day starts at the first revocation: the mark is a store-side set-if-absent, so a later strike (``earlier``: a time
    is already there) leaves the stored time alone. The switch-off is written only while a mark is stored, in its own
    statement, and the caches of the connector's org are dropped."""
    graph = _StoredApp()
    if earlier is not None:
        graph.doc[CREDENTIALS_REVOKED_AT] = earlier
    service = _refresh_service(graph)
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock) as notify:
        await service._switch_off("c1", reason="invalid_grant")
    assert graph.calls[:2] == ["update_node_fields_if_match", "update_node_fields_if"]
    assert "update_node" not in graph.calls
    assert graph.doc[CREDENTIALS_REVOKED_AT] == (earlier if earlier is not None else graph.doc["updatedAtTimestamp"])
    assert (graph.doc["isAuthenticated"], graph.doc["isActive"]) == (False, False)
    notify.assert_awaited_once_with("c1", "o1")


@pytest.mark.asyncio
async def test_a_failed_revoked_mark_leaves_the_connector_for_the_next_scan_to_strike_again() -> None:
    """The mark's write fails while reads work. Nothing is switched off (the scan skips a connector whose isAuthenticated is
    False, so a switch-off without the mark would serve with no end); the failure is logged; the next scan picks the
    connector up, and its strike marks and switches it off."""
    graph = _StoredApp(fail=("update_node_fields_if_match",))
    service = _refresh_service(graph)
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock) as notify, \
         patch(f"{_REFRESH}.log_refresh_failure") as logged:
        assert await service._switch_off("c1", reason="invalid_grant") is False
    assert (graph.doc.get("isAuthenticated"), graph.doc.get("isActive"), graph.doc.get(CREDENTIALS_REVOKED_AT)) == (True, True, None), graph.doc
    assert logged.call_args.args[1] == "credential_refresh.revoked_mark_failed"
    service._send_app_disabled_event.assert_not_awaited()
    notify.assert_not_awaited()
    assert await service._filter_authenticated_oauth_connectors([dict(graph.doc)]) == [graph.doc]

    graph.fail = ()
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await service._switch_off("c1", reason="invalid_grant")                  # the next scan's strike
    assert isinstance(graph.doc[CREDENTIALS_REVOKED_AT], int) and graph.doc["isAuthenticated"] is False


@pytest.mark.asyncio
async def test_a_sign_in_between_the_mark_and_the_switch_off_keeps_the_connector_signed_in() -> None:
    """The strike's mark lands, then a sign-in clears it before the switch-off: the switch-off is refused in its statement (no
    mark is stored), so the signed-in connector is not left switched off with nothing that hides or retries it."""
    graph = _StoredApp()
    mark = graph.update_node_fields_if_match

    async def mark_then_sign_in(*a: object, **k: object) -> bool:
        applied = await mark(*a, **k)
        graph.doc.update({CREDENTIALS_REVOKED_AT: None, "isAuthenticated": True})
        return applied

    graph.update_node_fields_if_match = mark_then_sign_in
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await _refresh_service(graph)._switch_off("c1", reason="invalid_grant")
    assert (graph.doc["isAuthenticated"], graph.doc["isActive"], graph.doc[CREDENTIALS_REVOKED_AT]) == (True, True, None), graph.doc


@pytest.mark.asyncio
async def test_a_switch_off_moves_the_connectors_permission_epoch_without_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    """The refresh path names the connector's org, so its epoch moves and no 'not moved' warning is logged."""
    from app.services.cache import invalidation_hooks as hooks
    from app.services.permissions.epochs import connector_epoch_key

    bumped: list[str] = []

    class _Counters:
        async def bump(self, keys: list[str]) -> None:
            bumped.extend(keys)

    failures = hooks.epoch_bump_failures()
    hooks.init_permission_epochs(_Counters())
    try:
        with caplog.at_level(logging.WARNING, logger=hooks._logger.name):
            await _refresh_service(_StoredApp())._switch_off("c1", reason="invalid_grant")
    finally:
        hooks.reset_permission_epochs()
    assert bumped == [connector_epoch_key("o1", "c1")]
    assert hooks.epoch_bump_failures() == failures
    assert not [r for r in caplog.records if "permission epoch" in r.getMessage()]


@pytest.mark.asyncio
async def test_turning_sync_on_with_for_config_save_still_clears_the_marker() -> None:
    """An on is never an off for a configuration save; a connector that syncs is not off."""
    trace, _ = await _toggle_traced({"type": "sync", "enabled": True, "forConfigSave": True}, isActive=False, adminOffAt=5)
    assert [kw["updates"] for kw in _marker_writes(trace)] == [{ADMIN_OFF_AT: None, CONFIG_SAVE_OFF_AT: None}]
    assert [step for step, _ in trace][-1] == "notify"


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["true", 1, "yes"])
async def test_for_config_save_must_be_exactly_true(flag: object) -> None:
    _, request, _ = await _toggle_notified({"type": "sync", "enabled": False, "forConfigSave": flag}, isActive=True)
    assert isinstance(_written(request)[ADMIN_OFF_AT], int)


def _route_scope_checks(path: str, method: str) -> list:
    from app.connectors.api.router import router

    route = next(r for r in router.routes if getattr(r, "path", None) == path and method in r.methods)
    return [d.dependency for d in route.dependencies]


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes", [["connector:write"], ["connector:read"], ["connector:sync"], ["connector:write", "connector:sync"]])
async def test_the_setting_takes_exactly_the_toggles_scope(scopes: list[str]) -> None:
    """A token that may not turn the connector off may not change what an off hides."""
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1", "isOAuth": True, "oauthScopes": scopes}

    async def admitted(path: str, method: str) -> bool:
        from app.api.middlewares.auth import AuthRejected
        from app.connectors.api.router import (
            keep_connector_inside_connection,
            require_connector_not_locked,
        )

        not_scopes = (keep_connector_inside_connection, require_connector_not_locked)
        checks = [c for c in _route_scope_checks(path, method) if c not in not_scopes]
        assert checks, path
        try:
            for check in checks:
                await check(request)
        except AuthRejected as refused:
            assert refused.status_code == 403
            return False
        return True

    setting = await admitted("/api/v1/connectors/{connector_id}/records-when-off", "PUT")
    assert setting == await admitted("/api/v1/connectors/{connector_id}/toggle", "POST")
    assert setting is ("connector:sync" in scopes)


@pytest.mark.asyncio
async def test_a_sign_in_that_clears_the_revoked_time_drops_the_caches() -> None:
    """The connection test passed and the revoked time is cleared; caches keyed on the connector go with it."""
    from app.connectors.api.router import _build_and_store_connector

    connector = MagicMock()
    connector.init = AsyncMock(return_value=True)
    connector.test_connection_and_access = AsyncMock(return_value=True)
    connector.last_action_items = None
    registry = AsyncMock()
    registry.update_connector_instance = AsyncMock(return_value={"_key": "c1"})
    container = MagicMock()
    container.connectors_map = {}
    with patch("app.connectors.api.router.get_document_or_503", AsyncMock(return_value={"_key": "c1", "orgId": "o1", "scope": "team"})), \
         patch("app.connectors.api.router.ConnectorFactory.create_connector", AsyncMock(return_value=connector)), \
         patch("app.connectors.api.router.resolve_config_service", MagicMock()), \
         patch("app.connectors.api.router.build_graph_data_store", MagicMock()), \
         patch("app.connectors.api.router.get_data_entities_processor_cls", MagicMock()), \
         patch(_NOTIFY, new_callable=AsyncMock) as notify:
        await _build_and_store_connector(container, "c1", "Drive", registry, AsyncMock(), "u1", "o1",
                                         is_admin=True, logger=logging.getLogger("t"))
    assert registry.update_connector_instance.await_args.kwargs["updates"][CREDENTIALS_REVOKED_AT] is None
    notify.assert_awaited_once_with("c1", "o1")


def test_an_instance_reports_its_setting_with_absent_as_keep() -> None:
    from app.connectors.core.registry.connector_registry import ConnectorRegistry

    registry = ConnectorRegistry.__new__(ConnectorRegistry)
    meta = {"appGroup": "G", "config": {}}
    build = registry._build_connector_info
    assert build("Drive", meta, instance_data={"_key": "c1"})[RECORDS_WHEN_OFF] == "keep"
    assert build("Drive", meta, instance_data={"_key": "c1", RECORDS_WHEN_OFF: "hide"})[RECORDS_WHEN_OFF] == "hide"


def test_the_setting_is_refused_while_the_connector_is_locked() -> None:
    """A connector write: refused (409) while a sync holds the connector or it is being deleted, as the other writes are."""
    from app.connectors.api.router import require_connector_not_locked

    assert require_connector_not_locked in _route_scope_checks("/api/v1/connectors/{connector_id}/records-when-off", "PUT")


@pytest.mark.asyncio
async def test_an_admin_off_that_would_mark_a_locked_connector_is_refused_and_writes_nothing() -> None:
    with pytest.raises(HTTPException) as caught:
        await _toggle_notified({"type": "sync", "enabled": False}, isActive=False, isLocked=True, status="SYNCING")
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_a_retried_admin_off_of_a_locked_connector_already_marked_still_succeeds() -> None:
    result, request, _ = await _toggle_notified({"type": "sync", "enabled": False}, isActive=False, isLocked=True,
                                                status="SYNCING", adminOffAt=5)
    assert result["changed"] is False
    request.app.state.connector_registry.update_connector_instance.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_event_that_restores_the_marker_drops_the_caches_again() -> None:
    """The off committed and the caches were dropped; the event failed and the revert put the marker back, so a read
    between the two that cached the hidden state is dropped too."""
    from app.connectors.api.router import toggle_connector_instance
    from tests.unit.connectors.api import test_router_toggle_desired_state as h

    stored = h._instance(isActive=True)
    request, graph = h._request({"type": "sync", "enabled": False}), h._graph(stored)
    request.app.container.messaging_producer.send_message = AsyncMock(side_effect=RuntimeError("broker down"))
    graph.update_node_fields_if_match = AsyncMock(return_value=True)           # the revert applies
    registry = request.app.state.connector_registry
    registry.get_connector_instance = AsyncMock(return_value=h._api_view(stored))
    registry.update_connector_instance = AsyncMock(return_value={"updatedAtTimestamp": 1000})
    with patch(_NOTIFY, new_callable=AsyncMock) as notify, patch(h._BETA_PATCH, new_callable=AsyncMock), \
         patch(h._EVICT_PATCH, new_callable=AsyncMock), patch(h._CONFIG_PATCH, return_value=AsyncMock()), \
         patch(h._FILTERS_PATCH, new_callable=AsyncMock), patch(h._INIT_PATCH, new_callable=AsyncMock), \
         pytest.raises(HTTPException):
        await toggle_connector_instance("c1", request, graph_provider=graph)
    assert graph.update_node_fields_if_match.await_args.args[2][ADMIN_OFF_AT] is None    # restored as it was
    assert notify.await_count == 2


def _init_world(update: AsyncMock) -> tuple[MagicMock, MagicMock, AsyncMock]:
    connector = MagicMock()
    connector.init = AsyncMock(return_value=True)
    connector.test_connection_and_access = AsyncMock(return_value=True)
    connector.last_action_items = None
    registry = AsyncMock()
    registry.update_connector_instance = update
    container = MagicMock()
    container.connectors_map = {}
    return connector, container, registry


@pytest.mark.asyncio
@pytest.mark.parametrize("update", [AsyncMock(return_value=None), AsyncMock(side_effect=RuntimeError("store down"))],
                         ids=["not_written", "store_failed"])
async def test_a_sign_in_whose_clear_is_not_recorded_fails_and_keeps_no_connector(update: AsyncMock) -> None:
    """Kept with the clear unwritten, the next enable would reuse it and never clear the revoked time: the records of a
    hide-when-off connector would stay hidden after a passed connection test."""
    from app.connectors.api.router import _build_and_store_connector

    connector, container, registry = _init_world(update)
    with patch("app.connectors.api.router.get_document_or_503", AsyncMock(return_value={"_key": "c1", "orgId": "o1", "scope": "team"})), \
         patch("app.connectors.api.router.ConnectorFactory.create_connector", AsyncMock(return_value=connector)), \
         patch("app.connectors.api.router.resolve_config_service", MagicMock()), \
         patch("app.connectors.api.router.build_graph_data_store", MagicMock()), \
         patch("app.connectors.api.router.get_data_entities_processor_cls", MagicMock()), \
         patch("app.connectors.api.router.dispose_connector", new_callable=AsyncMock) as dispose, \
         patch(_NOTIFY, new_callable=AsyncMock) as notify, pytest.raises(HTTPException) as caught:
        await _build_and_store_connector(container, "c1", "Drive", registry, AsyncMock(), "u1", "o1",
                                         is_admin=True, logger=logging.getLogger("t"))
    assert caught.value.status_code == 500                                  # a store failure, never blamed on the source
    assert registry.update_connector_instance.await_args.kwargs["raise_on_error"] is True
    assert "c1" not in container.connectors_map
    dispose.assert_awaited_once_with(connector)
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_turn_on_never_touches_the_stored_marker() -> None:
    """A turn-on whose event fails never cleared the admin-off marker (it is cleared only after the event is published), so
    neither the flip nor its revert writes it, and a connector an admin turned off stays hidden under ``hide``."""
    from app.connectors.api.router import toggle_connector_instance
    from tests.unit.connectors.api import test_router_toggle_desired_state as h

    stored = h._instance(isActive=False, adminOffAt=5, recordsWhenOff="hide")
    request, graph = h._request({"type": "sync", "enabled": True}), h._graph(stored)
    request.app.container.messaging_producer.send_message = AsyncMock(side_effect=RuntimeError("broker down"))
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    registry = request.app.state.connector_registry
    registry.get_connector_instance = AsyncMock(return_value=h._api_view(stored))
    registry.update_connector_instance = AsyncMock(return_value={"updatedAtTimestamp": 1000})
    with patch(_NOTIFY, new_callable=AsyncMock), patch(h._BETA_PATCH, new_callable=AsyncMock), \
         patch(h._EVICT_PATCH, new_callable=AsyncMock), patch(h._CONFIG_PATCH, return_value=AsyncMock()), \
         patch(h._FILTERS_PATCH, new_callable=AsyncMock), patch(h._INIT_PATCH, new_callable=AsyncMock), \
         patch("app.connectors.api.router._send_revert_disabled", new_callable=AsyncMock), \
         pytest.raises(HTTPException):
        await toggle_connector_instance("c1", request, graph_provider=graph)
    assert ADMIN_OFF_AT not in _written(request)                                        # the flip kept it
    assert ADMIN_OFF_AT not in graph.update_node_fields_if_match.await_args.args[2]   # and the revert has nothing to restore


@pytest.mark.asyncio
async def test_a_toggle_of_a_connector_removed_since_it_was_read_is_not_found() -> None:
    from app.connectors.api.router import toggle_connector_instance
    from tests.unit.connectors.api import test_router_toggle_desired_state as h

    request, graph = h._request({"type": "sync", "enabled": False}), h._graph()
    graph.get_document = AsyncMock(side_effect=lambda key, collection, **_: None if collection == "apps" else {"_key": "o1"})
    request.app.state.connector_registry.get_connector_instance = AsyncMock(return_value=h._instance())
    with patch(h._BETA_PATCH, new_callable=AsyncMock), pytest.raises(HTTPException) as caught:
        await toggle_connector_instance("c1", request, graph_provider=graph)
    assert caught.value.status_code == 404
    request.app.state.connector_registry.update_connector_instance.assert_not_awaited()


def _with_stored_credentials(service: MagicMock, **credentials: str) -> MagicMock:
    service.configuration_service = MagicMock()
    service.configuration_service.get_config = AsyncMock(return_value={"credentials": credentials})
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected, stored", [
    ({"refresh_token": "old"}, {"refresh_token": "new"}),
    ({"access_token_digest": hashlib.sha256(b"old").hexdigest()}, {"access_token": "new"}),
])
async def test_a_sign_in_between_the_last_strike_and_the_mark_keeps_the_connector_signed_in(rejected: dict, stored: dict) -> None:
    """The last strike was counted against the old credential; a sign-in stored a new one before the mark was written. The
    mark this strike wrote is taken back and nothing is switched off, so the new sign-in is not turned off or hidden."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    service = _with_stored_credentials(_refresh_service(graph), **stored)
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        switched = await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(**rejected))
    assert switched is False
    assert (graph.doc["isAuthenticated"], graph.doc["isActive"], graph.doc.get(CREDENTIALS_REVOKED_AT)) == (True, True, None), graph.doc
    service._send_app_disabled_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_earlier_strikes_mark_is_left_when_the_credential_changed() -> None:
    """Only this strike's own mark is taken back: one an earlier strike wrote is the sign-in's to clear."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    graph.doc[CREDENTIALS_REVOKED_AT] = 7
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
    assert (graph.doc["isAuthenticated"], graph.doc[CREDENTIALS_REVOKED_AT]) == (True, 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [{"refresh_token": "old"}, {}, None])
async def test_the_rejected_credential_still_stored_or_unreadable_is_switched_off(stored: dict | None) -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    service = _refresh_service(graph)
    service.configuration_service = MagicMock()
    service.configuration_service.get_config = (
        AsyncMock(side_effect=ConnectionError("kv down")) if stored is None else AsyncMock(return_value={"credentials": stored})
    )
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
    assert graph.doc["isAuthenticated"] is False and isinstance(graph.doc[CREDENTIALS_REVOKED_AT], int)


@pytest.mark.asyncio
async def test_the_last_refresh_strike_passes_the_rejected_token_to_the_switch_off() -> None:
    from app.connectors.core.base.token_service.oauth_service import (
        RefreshTokenInvalidError,
    )
    from app.connectors.core.base.token_service.token_refresh_service import (
        MAX_REFRESH_TOKEN_INVALID_FAILURES,
        RejectedCredential,
    )

    service = _with_stored_credentials(_refresh_service(_StoredApp()), refresh_token="old")
    service._invalid_refresh_failures = {"c1": MAX_REFRESH_TOKEN_INVALID_FAILURES - 1}
    service._mark_connector_unauthenticated = AsyncMock()
    await service._handle_refresh_token_invalid("c1", RefreshTokenInvalidError("invalid_grant"), "old")
    service._mark_connector_unauthenticated.assert_awaited_once_with("c1", rejected=RejectedCredential(refresh_token="old"))


async def _armed_timer(service: MagicMock) -> asyncio.Task:
    timer = asyncio.create_task(asyncio.sleep(3600))
    service._refresh_tasks["c1"] = timer
    service._scheduled_at["c1"] = "next"
    return timer


@pytest.mark.asyncio
async def test_a_switch_off_skipped_for_a_new_sign_in_keeps_its_refresh_timer() -> None:
    """The old token's last strike lands after a sign-in stored a new one and armed its refresh timer. The switch-off is
    skipped, and the timer stays: cancelling it would leave the signed-in connector with no refresh until the next scan."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    service = _with_stored_credentials(_refresh_service(_StoredApp()), refresh_token="new")
    timer = await _armed_timer(service)
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await service._mark_connector_unauthenticated("c1", rejected=RejectedCredential(refresh_token="old"))
    await asyncio.sleep(0)
    assert not timer.cancelled() and service._refresh_tasks["c1"] is timer and service._scheduled_at["c1"] == "next"
    timer.cancel()


@pytest.mark.asyncio
async def test_a_written_switch_off_stops_the_rejected_credentials_timer_but_not_a_newer_one() -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    service = _with_stored_credentials(_refresh_service(_StoredApp()), refresh_token="old")
    timer = await _armed_timer(service)
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await service._mark_connector_unauthenticated("c1", rejected=RejectedCredential(refresh_token="old"))
    await asyncio.sleep(0)
    assert timer.cancelled() and "c1" not in service._scheduled_at

    graph = _StoredApp()
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="old")
    old = await _armed_timer(service)
    update = graph.update_node_fields_if

    async def sign_in_arms_a_timer_meanwhile(*a: object, **k: object) -> bool:
        service._refresh_tasks["c1"] = newer
        return await update(*a, **k)

    newer = asyncio.create_task(asyncio.sleep(3600))
    graph.update_node_fields_if = sign_in_arms_a_timer_meanwhile
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await service._mark_connector_unauthenticated("c1", rejected=RejectedCredential(refresh_token="old"))
    await asyncio.sleep(0)
    assert not newer.cancelled() and service._refresh_tasks["c1"] is newer
    old.cancel()
    newer.cancel()


def _take_back_fails(graph: _StoredApp) -> None:
    """The strike's mark is written; taking it back (any conditional write that sets the mark to None) fails while the store
    is down."""
    def failing(write: Any) -> Any:  # noqa: ANN401
        async def failing_take_back(key: str, collection: str, updates: dict, guard: object, *a: object, **k: object) -> bool:
            if updates.get(CREDENTIALS_REVOKED_AT, 0) is None and graph.down:
                graph.calls.append("take_back_failed")
                raise ConnectionError("store blip")
            return await write(key, collection, updates, guard, *a, **k)
        return failing_take_back

    graph.down = True
    graph.update_node_fields_if = failing(graph.update_node_fields_if)
    graph.update_node_fields_if_match = failing(graph.update_node_fields_if_match)


async def _scan(service: MagicMock, graph: _StoredApp) -> AsyncMock:
    graph.get_nodes_by_filters = AsyncMock(side_effect=lambda _c, f: [dict(graph.doc)] if f["authType"] == "OAUTH" else [])
    service._filter_authenticated_oauth_connectors = AsyncMock(return_value=[])
    service._process_connectors_for_refresh = AsyncMock()
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock) as notify:
        await service._refresh_org_tokens("o1")
    return notify


@pytest.mark.asyncio
async def test_a_failed_take_back_of_a_strikes_mark_is_retried_by_the_next_scan() -> None:
    """A sign-in replaced the rejected credential, and the strike's take-back of its own mark failed. The sign-in has already
    run and refreshes never clear a mark, so the next scan takes it back, with the time it wrote, and drops the caches."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    _take_back_fails(graph)
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock), \
         patch(f"{_REFRESH}.log_refresh_failure") as logged:
        assert await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old")) is False
    marked_at = graph.doc[CREDENTIALS_REVOKED_AT]
    assert isinstance(marked_at, int) and graph.doc["isAuthenticated"] is True
    assert logged.call_args.args[1] == "credential_refresh.revoked_mark_failed"

    with patch(f"{_REFRESH}.log_refresh_failure"):
        await _scan(service, graph)                      # still down: kept for the scan after
    assert graph.doc[CREDENTIALS_REVOKED_AT] == marked_at

    graph.down = False
    notify = await _scan(service, graph)
    assert graph.doc[CREDENTIALS_REVOKED_AT] is None
    notify.assert_awaited_once_with("c1", "o1")
    assert graph.calls.count("take_back_failed") == 2

    graph.calls.clear()
    await _scan(service, graph)                          # done: nothing more is written
    assert not {"update_node_fields_if", "update_node_fields_if_match"} & set(graph.calls)


@pytest.mark.asyncio
async def test_a_retried_take_back_leaves_a_mark_a_later_strike_wrote() -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    _take_back_fails(graph)
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock), patch(f"{_REFRESH}.log_refresh_failure"):
        await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
    graph.doc[CREDENTIALS_REVOKED_AT] = 1                # a sign-in cleared it, and a strike on the new credential wrote its own
    graph.down = False
    notify = await _scan(service, graph)
    assert graph.doc[CREDENTIALS_REVOKED_AT] == 1
    notify.assert_not_awaited()
    graph.calls.clear()
    await _scan(service, graph)
    assert not {"update_node_fields_if", "update_node_fields_if_match"} & set(graph.calls)


@pytest.mark.asyncio
async def test_a_later_strike_that_switches_off_under_a_queued_mark_ends_its_take_back() -> None:
    """The old credential's strike wrote T and its take-back failed. The replacement credential is then rejected too: its strike
    finds T, keeps it (the day is not restarted) and switches the connector off under it. The next scan must not take T back:
    the connector stays off, so under hide its records stay hidden."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    _take_back_fails(graph)
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock), patch(f"{_REFRESH}.log_refresh_failure"):
        await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
    marked_at = graph.doc[CREDENTIALS_REVOKED_AT]
    graph.down = False
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="new"))
    assert graph.doc["isAuthenticated"] is False and graph.doc[CREDENTIALS_REVOKED_AT] == marked_at

    await _scan(service, graph)
    assert graph.doc[CREDENTIALS_REVOKED_AT] == marked_at


@pytest.mark.asyncio
async def test_a_queued_take_back_leaves_a_mark_a_switch_off_in_another_process_adopted() -> None:
    """The old credential's strike wrote T in one process and its take-back failed, so that process queued it. The replacement
    credential is then rejected and switched off under T by another process, whose queue is not this one's. This process's
    next scan must not take T back: the take-back is refused in the store's statement once the connector is switched off."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    _take_back_fails(graph)
    first = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock), patch(f"{_REFRESH}.log_refresh_failure"):
        await first._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
    marked_at = graph.doc[CREDENTIALS_REVOKED_AT]
    assert first._marks_to_take_back == {"c1": marked_at}
    graph.down = False
    other = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await other._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="new"))
    assert graph.doc["isAuthenticated"] is False and graph.doc[CREDENTIALS_REVOKED_AT] == marked_at

    notify = await _scan(first, graph)
    assert graph.doc[CREDENTIALS_REVOKED_AT] == marked_at
    notify.assert_not_awaited()
    assert first._marks_to_take_back == {}


@pytest.mark.asyncio
async def test_a_switch_off_refused_in_its_statement_sends_no_app_disabled_and_tells_no_one() -> None:
    """The mark is removed between the strike's mark and its switch-off (another process's take-back, or a sign-in). The
    switch-off's statement is refused; nothing was published before it, so the connector's sync is not stopped, it is not left
    off without a mark, and its owner is not told it was switched off."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    service._send_app_disabled_event = AsyncMock(return_value=True)
    service._notify_switched_off = AsyncMock(return_value=True)
    write = graph.update_node_fields_if

    async def mark_removed_first(key: str, collection: str, updates: dict, conditions: list, *a: object, **k: object) -> bool:
        if updates.get("isAuthenticated") is False:
            graph.doc[CREDENTIALS_REVOKED_AT] = None
        return await write(key, collection, updates, conditions, *a, **k)

    graph.update_node_fields_if = mark_removed_first
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        told = await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="new"))
    assert told is False
    assert (graph.doc["isAuthenticated"], graph.doc["isActive"], graph.doc.get(CREDENTIALS_REVOKED_AT)) == (True, True, None)
    service._send_app_disabled_event.assert_not_awaited()
    service._notify_switched_off.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_switch_off_publishes_app_disabled_only_after_its_statement_landed() -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="old")
    seen: list[object] = []
    service._send_app_disabled_event = AsyncMock(
        side_effect=lambda _c, **_k: seen.append((graph.doc["isAuthenticated"], graph.doc["isActive"])) or True,
    )
    service._notify_switched_off = AsyncMock(return_value=True)
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        assert await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old")) is True
    # The event went out once the connector was signed out and turned off under the mark: it only stops the sync.
    assert seen == [(False, False)]


@pytest.mark.asyncio
async def test_a_switch_off_under_a_queued_mark_empties_this_process_queue_at_once() -> None:
    """The strike that switches off under a mark this process still means to take back drops that take-back at once, so this
    process writes no retry for it (the store would refuse it too, once the connector is off)."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    _take_back_fails(graph)
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="new")
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock), patch(f"{_REFRESH}.log_refresh_failure"):
        await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
        assert service._marks_to_take_back
        graph.down = False
        await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="new"))
    assert graph.doc["isAuthenticated"] is False
    assert service._marks_to_take_back == {}


@pytest.mark.asyncio
async def test_a_direct_write_refused_after_a_sign_in_leaves_it_on_and_tells_no_one() -> None:
    """Bus down: the switch-off statement lands, then a sign-in clears the mark before the direct isActive write. That write is
    refused under the mark, so the connector stays on and signed in: no "switched off" notice, no deauthenticated line."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="old")
    service._send_app_disabled_event = AsyncMock(return_value=False)
    service._notify_switched_off = AsyncMock(return_value=True)
    write = graph.update_node_fields_if

    async def sign_in_first(key: str, collection: str, updates: dict, conditions: list, *a: object, **k: object) -> bool:
        if updates.get("isActive") is False:
            graph.doc.update({CREDENTIALS_REVOKED_AT: None, "isAuthenticated": True})
        return await write(key, collection, updates, conditions, *a, **k)

    graph.update_node_fields_if = sign_in_first
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock), \
         patch(f"{_REFRESH}.log_deauthenticated") as deauthenticated, patch(f"{_REFRESH}.log_event") as logged:
        told = await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
    assert told is False
    assert (graph.doc["isAuthenticated"], graph.doc["isActive"], graph.doc.get(CREDENTIALS_REVOKED_AT)) == (True, True, None)
    service._notify_switched_off.assert_not_awaited()
    service._send_app_disabled_event.assert_not_awaited()
    deauthenticated.assert_not_called()
    assert logged.call_args.kwargs["reason"] == "mark_removed"


@pytest.mark.asyncio
async def test_a_direct_write_that_fails_is_not_reported_as_switched_off() -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="old")
    service._send_app_disabled_event = AsyncMock(return_value=False)
    service._notify_switched_off = AsyncMock(return_value=True)
    write = graph.update_node_fields_if

    async def store_down_for_is_active(key: str, collection: str, updates: dict, conditions: list, *a: object, **k: object) -> bool:
        if updates.get("isActive") is False:
            raise ConnectionError("store blip")
        return await write(key, collection, updates, conditions, *a, **k)

    graph.update_node_fields_if = store_down_for_is_active
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock), \
         patch(f"{_REFRESH}.log_deauthenticated") as deauthenticated, patch(f"{_REFRESH}.log_refresh_failure"):
        told = await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old"))
    assert told is False
    assert (graph.doc["isAuthenticated"], graph.doc["isActive"]) == (False, True)   # unfinished: the next scan finishes it
    service._notify_switched_off.assert_not_awaited()
    deauthenticated.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("bus", [True, False])
async def test_the_scan_finishes_a_switch_off_that_stopped_after_its_statement(bus: bool) -> None:
    """A process stopped after the switch-off statement and before its publish: the connector is signed out under the mark but
    still on. The next scan finishes it (publishes appDisabled, or writes isActive under the mark) and tells the owner."""
    graph = _StoredApp()
    graph.doc.update({"isAuthenticated": False, "isActive": True, CREDENTIALS_REVOKED_AT: 7})
    service = _refresh_service(graph)
    service._told_switched_off = {}
    service._send_app_disabled_event = AsyncMock(return_value=bus)
    service._notify_switched_off = AsyncMock(return_value=True)
    await _scan(service, graph)
    assert graph.doc["isActive"] is False                         # written first, under the mark, bus up or down
    service._send_app_disabled_event.assert_awaited_once_with("c1", toggle_seq=0)  # never toggled
    service._notify_switched_off.assert_awaited_once_with("c1")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    {"isAuthenticated": True, "isActive": True, CREDENTIALS_REVOKED_AT: 7},     # signed in (a strike's mark, not switched off yet)
    {"isAuthenticated": False, "isActive": False, CREDENTIALS_REVOKED_AT: 7},   # switched off and finished
    {"isAuthenticated": False, "isActive": True, CREDENTIALS_REVOKED_AT: None},  # signed out with no mark: not this switch-off's
])
async def test_the_scan_leaves_every_other_state_alone(state: dict) -> None:
    graph = _StoredApp()
    graph.doc.update(state)
    service = _refresh_service(graph)
    service._send_app_disabled_event = AsyncMock(return_value=True)
    service._notify_switched_off = AsyncMock(return_value=True)
    await _scan(service, graph)
    service._send_app_disabled_event.assert_not_awaited()
    service._notify_switched_off.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_sign_in_between_the_scan_read_and_its_finish_publishes_nothing_with_the_bus_up() -> None:
    """The scan reads an unfinished switch-off; a sign-in lands before it finishes. The finish's own write is refused (the mark
    is gone, the connector signed in), so it publishes nothing: no consumer stops the reconnected connector, no one is told."""
    graph = _StoredApp()
    graph.doc.update({"isAuthenticated": False, "isActive": True, CREDENTIALS_REVOKED_AT: 7})
    service = _refresh_service(graph)
    service._send_app_disabled_event = AsyncMock(return_value=True)
    service._notify_switched_off = AsyncMock(return_value=True)
    read = graph.get_document

    async def sign_in_after_the_read(key: str, collection: str, *a: object, **k: object) -> dict:
        doc = await read(key, collection, *a, **k)
        graph.doc.update({"isAuthenticated": True, CREDENTIALS_REVOKED_AT: None})
        return doc

    graph.get_document = sign_in_after_the_read
    await _scan(service, graph)
    assert (graph.doc["isAuthenticated"], graph.doc["isActive"], graph.doc.get(CREDENTIALS_REVOKED_AT)) == (True, True, None)
    service._send_app_disabled_event.assert_not_awaited()
    service._notify_switched_off.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_scans_of_an_unfinished_switch_off_tell_the_owner_once() -> None:
    """Two scanners (two processes, or a scan while the consumer lags) finish the same switch-off: only the one whose write
    turned it off publishes and tells."""
    graph = _StoredApp()
    graph.doc.update({"isAuthenticated": False, "isActive": True, CREDENTIALS_REVOKED_AT: 7})
    first, second = _refresh_service(graph), _refresh_service(graph)
    for service in (first, second):
        service._send_app_disabled_event = AsyncMock(return_value=True)
        service._notify_switched_off = AsyncMock(return_value=True)
    await asyncio.gather(_scan(first, graph), _scan(second, graph))
    await _scan(first, graph)
    told = first._notify_switched_off.await_count + second._notify_switched_off.await_count
    published = first._send_app_disabled_event.await_count + second._send_app_disabled_event.await_count
    assert (told, published, graph.doc["isActive"]) == (1, 1, False)


@pytest.mark.asyncio
async def test_the_app_disabled_event_is_numbered_with_the_connector_toggle() -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )

    graph = _StoredApp()
    graph.doc.update({"toggleSeq": 9, "type": "Jira", "appGroup": "Atlassian", "scope": "team"})
    service = TokenRefreshService.__new__(TokenRefreshService)
    service.logger, service.graph_provider = logging.getLogger("t"), graph
    producer = MagicMock()
    producer.send_message = AsyncMock()
    service._messaging_producer = producer
    assert await service._send_app_disabled_event("c1") is True
    payload = producer.send_message.await_args.kwargs["message"]["payload"]
    assert (payload["connectorId"], payload["toggleSeq"]) == ("c1", 9)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_seq, sent_seq", [(9, 9), (None, 0)])
async def test_the_switch_off_event_carries_the_toggle_read_before_its_write(stored_seq: int | None, sent_seq: int) -> None:
    """A sign-in and an enable that land between the switch-off write and the publish number the connector past the event, so
    the consumer skips it instead of turning the re-enabled connector off."""
    graph = _StoredApp()
    graph.doc.update({"isAuthenticated": False, "isActive": True, CREDENTIALS_REVOKED_AT: 7, "toggleSeq": stored_seq,
                      "type": "Jira", "appGroup": "Atlassian", "scope": "team"})
    service = _refresh_service(graph)
    del service._send_app_disabled_event
    producer = MagicMock()
    producer.send_message = AsyncMock()
    service._messaging_producer = producer
    write = graph.update_node_fields_if

    async def sign_in_and_enable_after_the_write(*a: object, **k: object) -> bool:
        written = await write(*a, **k)
        graph.doc.update({"isAuthenticated": True, CREDENTIALS_REVOKED_AT: None, "isActive": True,
                          "toggleSeq": (stored_seq or 0) + 1})
        return written

    graph.update_node_fields_if = sign_in_and_enable_after_the_write
    assert (await service._finish_switch_off("c1", reason="test")).event_sent is True
    payload = producer.send_message.await_args.kwargs["message"]["payload"]
    assert payload["toggleSeq"] == sent_seq
    from app.services.messaging.kafka.handlers.entity import (
        _superseded_by_a_newer_toggle,
    )

    assert _superseded_by_a_newer_toggle(payload, graph.doc) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_a_connector_switched_off_for_a_revoked_sign_in_cannot_be_turned_on_without_signing_in(cached: bool) -> None:
    """Turned off because the source stopped accepting its sign-in (mark set, signed out): the enable is refused with what to
    do, before any write, event or connector start, whether or not a built connector is cached."""
    trace, answer = await _toggle_traced(
        {"type": "sync", "enabled": True}, cached=cached, isActive=False, isAuthenticated=False, credentialsRevokedAt=5,
    )
    assert isinstance(answer, HTTPException) and answer.status_code == 400
    assert answer.detail == "Sign in again to turn this connector back on."
    assert trace == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    {"isAuthenticated": True, "credentialsRevokedAt": 5},    # signed in again (a sign-in clears the mark; a strike's mark)
    {"isAuthenticated": False, "credentialsRevokedAt": None},  # signed out for another reason: the existing checks decide
])
async def test_the_revoked_sign_in_refusal_needs_both_the_mark_and_the_sign_out(state: dict) -> None:
    trace, answer = await _toggle_traced({"type": "sync", "enabled": True}, isActive=False, **state)
    assert not (isinstance(answer, HTTPException) and answer.detail == "Sign in again to turn this connector back on.")


# The same refusal for an OAuth connector that still holds a (rejected) token pair: the OAuth branch's own check only looks for an
# access token, so the mark and the sign-out must decide before it.
_ROUTER = "app.connectors.api.router"


def _oauth_stored(**o: object) -> dict[str, Any]:
    return {"_key": "c1", "type": "Drive", "scope": "team", "createdBy": "u1", "authType": "OAUTH", "isActive": False,
            "isAgentActive": False, "supportsAgent": True, "isConfigured": True, "name": "Drive", "appGroup": "Google Workspace",
            "isAuthenticated": False, "credentialsRevokedAt": 1_700_000_000_000, "recordsWhenOff": "hide", **o}


async def _oauth_toggle(stored: dict[str, Any]) -> tuple[Any, dict[str, int]]:
    from app.connectors.api.router import toggle_connector_instance

    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    request.headers = {}
    request.json = AsyncMock(return_value={"type": "sync", "enabled": True})
    request.app.container.logger.return_value = logging.getLogger("t")
    request.app.container.messaging_producer = AsyncMock()
    registry = request.app.state.connector_registry = AsyncMock()

    async def get_document(key: str, collection: str, *_a: object, **_k: object) -> dict[str, Any]:
        return stored if collection == "apps" else {"_key": "o1", "accountType": "free"}
    graph = AsyncMock()
    graph.get_document = AsyncMock(side_effect=get_document)
    graph.begin_transaction = AsyncMock(return_value="txn1")
    graph.increment_node_field = AsyncMock(return_value=7)
    registry.get_connector_instance = AsyncMock(return_value={k: v for k, v in stored.items() if k not in ("adminOffAt", "configSaveOffAt")})
    registry.update_connector_instance = AsyncMock(return_value={"updatedAtTimestamp": 1000})
    init = AsyncMock()

    async def oauth_config(*_a: object, **_k: object) -> dict[str, Any]:
        return {"credentials": {"access_token": "stale-but-present", "refresh_token": "rejected"}}
    with patch(f"{_ROUTER}.check_beta_connector_access", new_callable=AsyncMock), patch(f"{_ROUTER}.evict_cached_connector", new_callable=AsyncMock), \
         patch(f"{_ROUTER}.resolve_config_service", return_value=AsyncMock()), patch(f"{_ROUTER}._validate_sync_filter_selections", new_callable=AsyncMock), \
         patch(f"{_ROUTER}._ensure_connector_initialized", init), patch(f"{_ROUTER}.read_oauth_config", side_effect=oauth_config):
        try:
            answer: Any = await toggle_connector_instance("c1", request, graph_provider=graph)
        except HTTPException as refused:
            answer = refused
    return answer, {"writes": registry.update_connector_instance.await_count, "seq": graph.increment_node_field.await_count,
                    "events": request.app.container.messaging_producer.send_message.await_count, "init": init.await_count}


@pytest.mark.asyncio
async def test_an_oauth_connector_holding_a_rejected_token_cannot_be_turned_on_without_signing_in() -> None:
    answer, done = await _oauth_toggle(_oauth_stored())
    assert isinstance(answer, HTTPException) and answer.status_code == 400, (answer, done)
    assert answer.detail == "Sign in again to turn this connector back on."
    assert done == {"writes": 0, "seq": 0, "events": 0, "init": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [{"isAuthenticated": True}, {"credentialsRevokedAt": None}])
async def test_an_oauth_turn_on_goes_through_when_signed_in_or_never_marked(state: dict) -> None:
    answer, _done = await _oauth_toggle(_oauth_stored(**state))
    assert not isinstance(answer, HTTPException) and answer["changed"] is True, answer


# The owed-notice marker: written with isActive false, removed only once appDisabled and the owner notice are both out.
_PENDING = ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT


def _switched_off_unsent(pending_at: int, **o: object) -> _StoredApp:
    graph = _StoredApp()
    graph.doc.update({"isAuthenticated": False, "isActive": False, CREDENTIALS_REVOKED_AT: 7, "toggleSeq": 4, _PENDING: pending_at, **o})
    return graph


@pytest.mark.asyncio
@pytest.mark.parametrize("event_sent, told, kept", [
    (True, True, False),     # both out: removed
    (True, None, False),     # no one to tell: removed
    (True, False, True),     # the notice failed: kept for the scan
    (False, True, True),     # the event did not go out (bus down): kept
])
async def test_a_switch_off_removes_its_marker_only_once_the_event_and_the_notice_are_out(
    event_sent: bool, told: bool | None, kept: bool,
) -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    graph = _StoredApp()
    service = _with_stored_credentials(_refresh_service(graph), refresh_token="old")
    seen: list[object] = []
    service._send_app_disabled_event = AsyncMock(side_effect=lambda _c, **_k: seen.append(graph.doc.get(_PENDING)) or event_sent)
    service._notify_switched_off = AsyncMock(return_value=told)
    with patch(f"{_REFRESH}.notify_connector_permissions_changed", new_callable=AsyncMock):
        assert await service._switch_off("c1", reason="invalid_grant", rejected=RejectedCredential(refresh_token="old")) is bool(told)
    assert isinstance(seen[0], int)                        # written with isActive false, before anything is sent
    assert graph.doc["isActive"] is False
    assert (_PENDING in graph.doc) is kept, graph.doc
    assert graph.doc.get(_PENDING, "absent") is not None   # removed, never left null


@pytest.mark.asyncio
async def test_the_scan_sends_an_owed_notice_past_its_lease_with_the_stored_toggle_and_removes_it() -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        SWITCH_OFF_NOTICE_LEASE_MS,
    )
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    graph = _switched_off_unsent(get_epoch_timestamp_in_ms() - SWITCH_OFF_NOTICE_LEASE_MS - 1)
    service = _refresh_service(graph)
    service._send_app_disabled_event = AsyncMock(return_value=True)
    service._notify_switched_off = AsyncMock(return_value=True)
    await _scan(service, graph)
    service._send_app_disabled_event.assert_awaited_once_with("c1", toggle_seq=4)
    service._notify_switched_off.assert_awaited_once_with("c1")
    assert _PENDING not in graph.doc and graph.doc["isActive"] is False
    await _scan(service, graph)
    assert (service._send_app_disabled_event.await_count, service._notify_switched_off.await_count) == (1, 1)


@pytest.mark.asyncio
async def test_a_failed_notice_keeps_the_marker_and_a_later_scan_sends_it_again() -> None:
    from app.connectors.core.base.token_service import token_refresh_service as trs

    start = 1_000_000_000_000
    graph = _switched_off_unsent(start)
    service = _refresh_service(graph)
    service._send_app_disabled_event = AsyncMock(return_value=True)
    service._notify_switched_off = AsyncMock(side_effect=[False, True])
    with patch(f"{_REFRESH}.get_epoch_timestamp_in_ms", return_value=start + trs.SWITCH_OFF_NOTICE_LEASE_MS):
        await _scan(service, graph)
    claimed = start + trs.SWITCH_OFF_NOTICE_LEASE_MS
    assert graph.doc[_PENDING] == claimed                  # claimed, and kept: the notice did not go out
    with patch(f"{_REFRESH}.get_epoch_timestamp_in_ms", return_value=claimed + trs.SWITCH_OFF_NOTICE_LEASE_MS - 1):
        await _scan(service, graph)                        # within the claimer's lease: left to it
    assert service._notify_switched_off.await_count == 1
    with patch(f"{_REFRESH}.get_epoch_timestamp_in_ms", return_value=claimed + trs.SWITCH_OFF_NOTICE_LEASE_MS):
        await _scan(service, graph)
    assert service._notify_switched_off.await_count == 2 and _PENDING not in graph.doc


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    {"isAuthenticated": True, CREDENTIALS_REVOKED_AT: None},   # signed in again (a sign-in also removes the marker)
    {CREDENTIALS_REVOKED_AT: None},                             # the revoked mark is gone
])
async def test_the_scan_sends_no_owed_notice_for_a_connector_no_longer_off_for_a_revoked_sign_in(state: dict) -> None:
    from app.connectors.core.base.token_service.token_refresh_service import (
        SWITCH_OFF_NOTICE_LEASE_MS,
    )
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    graph = _switched_off_unsent(get_epoch_timestamp_in_ms() - SWITCH_OFF_NOTICE_LEASE_MS - 1, **state)
    service = _refresh_service(graph)
    service._send_app_disabled_event = AsyncMock(return_value=True)
    service._notify_switched_off = AsyncMock(return_value=True)
    await _scan(service, graph)
    service._notify_switched_off.assert_not_awaited()
    service._send_app_disabled_event.assert_not_awaited()
    assert graph.doc[_PENDING] < get_epoch_timestamp_in_ms() - SWITCH_OFF_NOTICE_LEASE_MS   # not claimed


class _ReadFails(_StoredApp):
    """The app's read fails as a graph provider's does: ``None`` unless the caller asks it to raise."""

    async def get_document(self, key: str, collection: str, *_a: object, raise_on_error: bool = False, **_k: object) -> None:
        self.calls.append("get_document")
        if raise_on_error:
            raise ConnectionError("store blip")


@pytest.mark.asyncio
async def test_a_failed_read_of_the_owner_is_a_failed_notice_and_the_marker_stays_for_the_scan() -> None:
    """A store failure is not "no one to tell": answered as that, the owed-notice marker went and the owner was never told."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        _SwitchedOff,
    )

    graph = _ReadFails()
    graph.doc[_PENDING] = 5
    service = _refresh_service(graph)
    del service._notify_switched_off
    service._messaging_producer = MagicMock()
    assert await service._notify_switched_off("c1") is False
    assert await service._tell_switched_off("c1", _SwitchedOff(pending_at=5, event_sent=True)) is False
    assert graph.doc[_PENDING] == 5


@pytest.mark.asyncio
async def test_a_failed_read_of_the_toggle_leaves_the_connector_on_for_the_next_scan() -> None:
    """Read as no app, the switch-off went out numbered 0, which the stored toggle supersedes, so the sync ran on."""
    graph = _ReadFails()
    graph.doc.update({"isAuthenticated": False, "isActive": True, CREDENTIALS_REVOKED_AT: 7, "toggleSeq": 4})
    service = _refresh_service(graph)
    assert await service._finish_switch_off("c1", reason="test") is None
    assert graph.doc["isActive"] is True and _PENDING not in graph.doc
    service._send_app_disabled_event.assert_not_awaited()


def test_the_toggle_routes_400_names_the_revoked_sign_in_refusal() -> None:
    from pathlib import Path

    import yaml

    spec = yaml.safe_load((Path(__file__).resolve().parents[5] / "nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml").read_text())
    described = spec["paths"]["/connectors/{connectorId}/toggle"]["post"]["responses"]["400"]["description"]
    assert "signed in again" in described
