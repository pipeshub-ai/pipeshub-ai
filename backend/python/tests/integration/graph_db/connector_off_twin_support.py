"""Hidden twins of a connector that is off: every read path of a record, on Neo4j, ArangoDB and PostgreSQL.

One world per case: a user reaches two connectors, ``on`` and ``off``, the same in every field except the off state under test
(``STATES``), each with one record the user holds a grant on. The user reaches them through one arm of the gate (``ARMS``): a
user-app relation (``gated``), a sign-in as a source account of the connector (``linked``, AUTHENTICATED_AS), as the creator with
that relation under a creator limit (``limited``), or as a member under an org limit, with no link (``org-limited``); each arm applies the off test itself, so each has its own twin. Every read path the product serves a record through answers for
both (``paths``). ``on`` is always served; ``off`` is served or hidden as the state's row says. The connector gate
(``app.services.graph_db.common.app_visibility``) decides it: hide when off, set by an admin, hides at once; revoked credentials
hide only after ``REVOKED_GRACE_MS``; an off for a configuration save hides only after ``CONFIG_SAVE_GRACE_MS``; a connector with no setting (made
before the setting existed) keeps serving; a setting it cannot read hides.

The PostgreSQL provider runs the same cases from ``postgres/test_connector_off_twin.py``.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.utils.time_conversion import get_epoch_timestamp_in_ms

HOUR_MS = 3_600_000
# Spelled out rather than imported: the twin must say the same against a tree that lacks the gate.
POLICY, ADMIN_OFF, REVOKED, CONFIG_SAVE_OFF = "recordsWhenOff", "adminOffAt", "credentialsRevokedAt", "configSaveOffAt"
MINUTE_MS = 60_000
READY = {"vectorMembershipBackfilled": True, "vectorMembershipBackfillExhausted": False}
ARMS = ("gated", "linked", "limited", "org-limited")


def states(now: int) -> dict[str, tuple[dict[str, Any], bool]]:
    """Each off state, as the fields its writer leaves on the app, and whether the connector is still served. The revoked
    times are set relative to now, which moves the clock the gate reads instead of faking it."""
    off = {"isActive": False}
    return {
        "hide_admin_off": ({**off, POLICY: "hide", ADMIN_OFF: now}, False),
        "keep_admin_off": ({**off, POLICY: "keep", ADMIN_OFF: now}, True),
        "hide_revoked_under_24h": ({**off, "isAuthenticated": False, POLICY: "hide", REVOKED: now - 23 * HOUR_MS}, True),
        "hide_revoked_over_24h": ({**off, "isAuthenticated": False, POLICY: "hide", REVOKED: now - 25 * HOUR_MS}, False),
        "keep_revoked_over_24h": ({**off, "isAuthenticated": False, POLICY: "keep", REVOKED: now - 25 * HOUR_MS}, True),
        # A configuration save turns sync off and drops the sign-in, and marks its own off: served while the save may still
        # come, hidden once that has passed (an abandoned save). One from before the marker existed has none: served.
        "hide_config_save_off": ({**off, "isAuthenticated": False, POLICY: "hide"}, True),
        "hide_config_save_off_under_30m": ({**off, "isAuthenticated": False, POLICY: "hide", CONFIG_SAVE_OFF: now - 29 * MINUTE_MS}, True),
        "hide_config_save_off_over_30m": ({**off, "isAuthenticated": False, POLICY: "hide", CONFIG_SAVE_OFF: now - 31 * MINUTE_MS}, False),
        "keep_config_save_off_over_30m": ({**off, "isAuthenticated": False, POLICY: "keep", CONFIG_SAVE_OFF: now - 31 * MINUTE_MS}, True),
        # Made before the setting existed: no field, so it keeps serving (the default rule for existing connectors).
        "existing_admin_off": ({**off, ADMIN_OFF: now}, True),
        # A value the gate does not know is read as hide (fail closed).
        "unknown_policy_admin_off": ({**off, POLICY: "HIDE ", ADMIN_OFF: now}, False),
        "deleting": ({"status": "DELETING"}, False),       # the gate's existing state, a positive control
    }


class World:
    def __init__(self, graph: Any, org: str, arm: str = "gated") -> None:  # noqa: ANN401
        run, self.now = uuid.uuid4().hex[:8], get_epoch_timestamp_in_ms()
        self.graph, self.org, self.arm = graph, org, arm
        self.user_key, self.user_id = f"u-{run}", f"uid-{run}"
        self.apps = {k: f"{k}-{run}" for k in ("on", "off")}
        self.records = {k: f"r-{k}-{run}" for k in self.apps}
        self.vrids = {k: f"v-{k}-{run}" for k in self.apps}
        self.sources = {k: f"src-{k}-{run}" for k in self.apps}       # the source accounts of the linked arm

    async def seed(self, cleanup: contextlib.AsyncExitStack) -> None:
        now, g = self.now, self.graph

        async def remove() -> None:
            with contextlib.suppress(Exception):
                await g.delete_nodes_and_edges(list(self.records.values()), CollectionNames.RECORDS.value)
                await g.delete_nodes_and_edges(list(self.apps.values()), CollectionNames.APPS.value)
                await g.delete_nodes_and_edges([self.user_key, *self.sources.values()], CollectionNames.USERS.value)
                if self.arm == "org-limited":
                    await g.delete_nodes_and_edges([self.org], CollectionNames.ORGS.value)
        cleanup.push_async_callback(remove)
        stamp = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
        assert await g.batch_upsert_nodes(
            [{"id": self.user_key, "userId": self.user_id, "orgId": self.org, "email": f"{self.user_id}@example.com",
              "fullName": "Off Twin", "isActive": True, **stamp}], collection=CollectionNames.USERS.value)
        limit = {"limited": {"accessLimit": "CREATOR", "createdBy": self.user_id},
                 "org-limited": {"accessLimit": "ORG", "permissionModel": "APP_LEVEL"}}.get(self.arm, {})
        assert await g.batch_upsert_nodes(
            [{"id": a, "orgId": self.org, "name": f"Drive {k}", "type": "Drive", "appGroup": "Google Workspace", "scope": "team",
              "isActive": True, "isAuthenticated": True, "isConfigured": True, **READY, **limit, **stamp} for k, a in self.apps.items()],
            collection=CollectionNames.APPS.value)
        assert await g.batch_upsert_nodes(
            [{"id": self.records[k], "orgId": self.org, "recordName": f"doc {k}", "recordType": "FILE", "origin": "CONNECTOR",
              "connectorName": "DRIVE", "connectorId": a, "externalRecordId": f"ext-{self.records[k]}", "version": 0,
              "virtualRecordId": self.vrids[k], "indexingStatus": "COMPLETED", "isDeleted": False, "mimeType": "text/plain",
              "sourceCreatedAtTimestamp": now, "sourceLastModifiedTimestamp": now, **stamp} for k, a in self.apps.items()],
            collection=CollectionNames.RECORDS.value)
        if self.arm in ("gated", "limited"):
            assert await g.batch_create_edges(
                [{"from_id": self.user_key, "from_collection": CollectionNames.USERS.value, "to_id": a, "to_collection": CollectionNames.APPS.value,
                  "syncState": "COMPLETED", "lastSyncUpdate": now, **stamp} for a in self.apps.values()],
                collection=CollectionNames.USER_APP_RELATION.value)
        elif self.arm == "org-limited":      # the limit names the org's members: a membership, and no link
            assert await g.batch_upsert_nodes([{"id": self.org, "isActive": True, "accountType": "enterprise", **stamp}], collection=CollectionNames.ORGS.value)
            assert await g.batch_create_edges(
                [{"from_id": self.user_key, "from_collection": CollectionNames.USERS.value, "to_id": self.org, "to_collection": CollectionNames.ORGS.value,
                  "entityType": "ORGANIZATION", **stamp}], collection=CollectionNames.BELONGS_TO.value)
        elif self.arm == "linked":
            assert await g.batch_upsert_nodes(
                [{"id": src, "orgId": self.org, "email": f"{src}@source.example.com", "fullName": "Source account", "isActive": True, **stamp}
                 for src in self.sources.values()], collection=CollectionNames.USERS.value)
            assert await g.batch_create_edges(
                [{"from_id": self.user_key, "from_collection": CollectionNames.USERS.value, "to_id": self.sources[k],
                  "to_collection": CollectionNames.USERS.value, "connectorId": a, **stamp} for k, a in self.apps.items()],
                collection=CollectionNames.AUTHENTICATED_AS.value)
        assert await g.batch_create_edges(
            [{"from_id": self.user_key, "from_collection": CollectionNames.USERS.value, "to_id": r, "to_collection": CollectionNames.RECORDS.value,
              "type": "USER", "role": "READER", **stamp} for r in self.records.values()],
            collection=CollectionNames.PERMISSION.value)

    async def set_off(self, fields: dict[str, Any]) -> None:
        """The off connector takes the state's fields, written as its writer writes them (``update_node``)."""
        assert await self.graph.update_node(self.apps["off"], CollectionNames.APPS.value, {**fields, "updatedAtTimestamp": self.now})

    async def paths(self) -> dict[str, set[str]]:
        """For each read path, which of ``on`` and ``off`` it serves."""
        g, org, key, uid = self.graph, self.org, self.user_key, self.user_id
        by_app = {a: k for k, a in self.apps.items()}
        by_rec = {r: k for k, r in self.records.items()}
        by_vrid = {v: k for k, v in self.vrids.items()}
        recs, vrids = list(self.records.values()), list(self.vrids.values())

        def named(ids: Any, table: dict[str, str]) -> set[str]:  # noqa: ANN401
            return {table[i] for i in ids if i in table}

        checked = await g.check_access(key, org, node_ids=recs)
        by_v = await g.check_access(key, org, virtual_record_ids=vrids)
        details = {k for k, r in self.records.items() if await g.check_record_access_with_details(uid, org, r)}
        return {
            "get_gated_apps": named((a.get("_key") or a.get("id") for a in await g.get_gated_apps(key, org)), by_app),
            "knowledge_hub_gate": named((await g.get_knowledge_hub_access_v3(key, org)).get("gated_app_ids") or (), by_app),
            "check_access_nodes": named(checked.node_ids, by_rec),
            "check_access_vrids": named(by_v.records_by_vrid, by_vrid),
            "accessible_virtual_record_ids": named(await g.get_accessible_virtual_record_ids(uid, org, raise_on_error=True), by_vrid),
            "filter_accessible_record_ids": named(await g.filter_accessible_record_ids(recs, uid, org), by_rec),
            "filter_accessible_virtual_record_ids": named(await g.filter_accessible_virtual_record_ids(vrids, uid, org), by_vrid),
            "record_with_details": details,
            "search_containers": named((await g.get_accessible_containers(uid, org)).app_ids, by_app),
            # Entity search's own app list: a hidden connector there takes the bounded candidate slots of a served one.
            "entity_search_apps": named((a["id"] for a in ((await g.get_entity_access_context(uid, org)) or {}).get("apps") or ()), by_app),
        }


def expect(served: bool) -> set[str]:
    return {"on", "off"} if served else {"on"}


async def check_state(world: World, state: str) -> None:
    fields, served = states(world.now)[state]
    before = await world.paths()
    assert all(v == {"on", "off"} for v in before.values()), before        # both served before the change
    await world.set_off(fields)
    after = await world.paths()
    want = expect(served)
    assert after == dict.fromkeys(after, want), {p: v for p, v in after.items() if v != want}


async def check_reconnect(world: World) -> None:
    """Hidden (admin off, and credentials revoked a day ago), then turned on and signed in again: served on every path, by the
    same provider, with no restart."""
    await world.set_off({"isActive": False, "isAuthenticated": False, POLICY: "hide", ADMIN_OFF: world.now,
                         REVOKED: world.now - 25 * HOUR_MS})
    hidden = await world.paths()
    assert hidden == dict.fromkeys(hidden, {"on"}), hidden
    await world.set_off({"isActive": True, "isAuthenticated": True, ADMIN_OFF: None, REVOKED: None})
    back = await world.paths()
    assert back == dict.fromkeys(back, {"on", "off"}), back


async def check_admin_off_then_policy_change(world: World) -> None:
    """The setting changed while the connector is off takes effect at the next read: keep serves, hide hides, keep again serves."""
    await world.set_off({"isActive": False, POLICY: "keep", ADMIN_OFF: world.now})
    for policy, want in (("keep", {"on", "off"}), ("hide", {"on"}), ("keep", {"on", "off"})):
        await world.set_off({POLICY: policy})
        got = await world.paths()
        assert got == dict.fromkeys(got, want), (policy, got)


async def check_revoked_mark_is_set_once(world: World) -> None:
    """The revoked time is set only while absent, by the store in one statement: a later strike never restarts the
    day, and a sign-in that clears it (a stored null on ArangoDB and PostgreSQL, a removed property on Neo4j) lets the next
    revocation set it again. Read back through the gate: the off connector stays hidden after the second strike."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )

    service = TokenRefreshService.__new__(TokenRefreshService)
    service.logger, service.graph_provider = logging.getLogger("connector-off-twin"), world.graph
    app = world.apps["off"]
    first = world.now - 25 * HOUR_MS
    await world.set_off({"isActive": False, POLICY: "hide"})
    assert await service._mark_credentials_revoked(app, first) is True
    assert await service._mark_credentials_revoked(app, world.now) is False          # a later strike: the day is not restarted
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    assert stored[REVOKED] == first, stored.get(REVOKED)
    got = await world.paths()
    assert got == dict.fromkeys(got, {"on"}), got
    await world.set_off({REVOKED: None, "isAuthenticated": True})                  # signed in again
    assert await service._mark_credentials_revoked(app, world.now) is True
    assert (await world.graph.get_document(app, CollectionNames.APPS.value))[REVOKED] == world.now


class _FailsOnce:
    """The store, except that its first call of ``name`` raises (a write the store refused, while reads still work); ``before`` runs
    after every read of the off app, and before the caller's next statement."""

    def __init__(self, graph: Any, name: str = "", before: Any = None) -> None:  # noqa: ANN401
        self._g, self._name, self._before, self.failed = graph, name, before, False

    def __getattr__(self, attr: str) -> Any:  # noqa: ANN401
        call = getattr(self._g, attr)
        if attr == self._name and not self.failed:
            async def fail(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
                self.failed = True
                raise ConnectionError("store refused the write")
            return fail
        if attr == "get_document" and self._before is not None:
            async def read(*a: Any, **k: Any) -> Any:  # noqa: ANN401
                doc = await call(*a, **k)
                await self._before()
                return doc
            return read
        return call


class _FailsTakeBack:
    """The store, except that a write setting the revoked mark to None raises (refused while reads and other writes work)."""

    def __init__(self, graph: Any) -> None:  # noqa: ANN401
        self._g = graph

    def __getattr__(self, attr: str) -> Any:  # noqa: ANN401
        return getattr(self._g, attr)

    async def update_node_fields_if(self, key: str, collection: str, updates: dict, conditions: list, *a: Any, **k: Any) -> bool:  # noqa: ANN401
        if REVOKED in updates and updates[REVOKED] is None:
            raise ConnectionError("store refused the write")
        return await self._g.update_node_fields_if(key, collection, updates, conditions, *a, **k)

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict, *a: Any, **k: Any) -> bool:  # noqa: ANN401
        if REVOKED in updates and updates[REVOKED] is None:
            raise ConnectionError("store refused the write")
        return await self._g.update_node_fields_if_match(key, collection, updates, expected, *a, **k)


class _BeforeSwitchOff:
    """The store, except that ``before`` runs once just before the switch-off's own statement (``isAuthenticated: False``
    under the mark): what another writer does between a strike's mark and its switch-off."""

    def __init__(self, graph: Any, before: Any) -> None:  # noqa: ANN401
        self._g, self._before = graph, before

    def __getattr__(self, attr: str) -> Any:  # noqa: ANN401
        return getattr(self._g, attr)

    async def update_node_fields_if(self, key: str, collection: str, updates: dict, conditions: list, *a: Any, **k: Any) -> bool:  # noqa: ANN401
        if updates.get("isAuthenticated") is False and self._before is not None:
            before, self._before = self._before, None
            await before()
        return await self._g.update_node_fields_if(key, collection, updates, conditions, *a, **k)


def _refresh_service(graph: Any) -> Any:  # noqa: ANN401
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )

    service = TokenRefreshService.__new__(TokenRefreshService)
    service.logger, service.graph_provider = logging.getLogger("connector-off-twin"), graph
    service._messaging_producer, service._told_switched_off = None, {}     # no event bus: the switch-off writes isActive itself
    service._refresh_tasks, service._scheduled_at, service._marks_to_take_back = {}, {}, {}
    service._cancelled_timers = set()
    return service


async def check_a_failed_revoked_mark_is_struck_again(world: World) -> None:
    """The revoked mark's write fails while reads work: the connector is left as it was, signed in, so the next refresh scan picks it
    up and strikes again; that strike marks it and switches it off, and once the day has passed its records are hidden on every path.
    The strikes' clock is set a day back (the gate reads the store's own clock, which is not faked)."""
    from unittest.mock import AsyncMock, patch

    app = world.apps["off"]
    await world.set_off({POLICY: "hide", "authType": "OAUTH"})
    service = _refresh_service(_FailsOnce(world.graph, "update_node_fields_if_match"))
    service._is_connector_authenticated = AsyncMock(return_value=True)      # it holds a refresh token in the config store
    with patch("app.connectors.core.base.token_service.token_refresh_service.get_epoch_timestamp_in_ms",
               return_value=world.now - 25 * HOUR_MS):
        await service._switch_off(app, reason="refresh_token_invalid")
        assert service.graph_provider.failed
        stored = await world.graph.get_document(app, CollectionNames.APPS.value)
        assert (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED)) == (True, True, None), stored
        listed = await world.graph.get_nodes_by_filters(CollectionNames.APPS.value, {"authType": "OAUTH", "orgId": world.org})  # as the scan lists
        assert [c.get("_key") or c.get("id") for c in await service._filter_authenticated_oauth_connectors(listed)] == [app]
        served = await world.paths()
        assert served == dict.fromkeys(served, {"on", "off"}), served
        await service._switch_off(app, reason="refresh_token_invalid")                # the next scan's strike
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    assert (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED)) == (False, False, world.now - 25 * HOUR_MS), stored
    hidden = await world.paths()
    assert hidden == dict.fromkeys(hidden, {"on"}), hidden


async def check_admin_off_mark_is_compare_and_set(world: World, *, turned_on_meanwhile: bool) -> None:
    """An admin turns off a connector that is already off; another admin turns it on after the toggle read it, and before the
    marker's write. The marker is written only while the connector is still off, so an on connector is never hidden. Without
    the race the marker lands and hides."""
    from unittest.mock import AsyncMock

    from app.connectors.api.router import _mark_admin_off
    from app.connectors.core.registry.connector_registry import ConnectorRegistry

    app = world.apps["off"]
    await world.set_off({"isActive": False, "isAuthenticated": False, POLICY: "hide"})    # off for a configuration save: no marker

    async def turn_on() -> None:
        await world.set_off({"isActive": True, "isAuthenticated": True})

    registry = ConnectorRegistry.__new__(ConnectorRegistry)
    registry.logger, registry._collection_name = logging.getLogger("connector-off-twin"), CollectionNames.APPS.value
    graph = _FailsOnce(world.graph, before=turn_on if turned_on_meanwhile else None)
    registry._get_graph_provider = AsyncMock(return_value=graph)
    registry._can_access_connector = AsyncMock(return_value=True)
    await _mark_admin_off(registry, app, world.user_id, world.org, is_admin=True)
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    got = await world.paths()
    if turned_on_meanwhile:
        assert (stored.get("isActive"), stored.get(ADMIN_OFF)) == (True, None), stored
        assert got == dict.fromkeys(got, {"on", "off"}), got
    else:
        assert isinstance(stored.get(ADMIN_OFF), int), stored
        assert got == dict.fromkeys(got, {"on"}), got


async def check_a_failed_mark_sends_no_app_disabled_event(world: World) -> None:
    """The mark fails, and the event bus is there: no appDisabled event goes out, so its consumer never turns the connector off
    without a mark (which the scan would then skip). A stand-in for the bus makes the consumer's write on the store."""
    from unittest.mock import AsyncMock

    app = world.apps["off"]
    await world.set_off({POLICY: "hide", "authType": "OAUTH"})
    service = _refresh_service(_FailsOnce(world.graph, "update_node_fields_if_match"))

    async def consumer(connector_id: str, **_numbered: object) -> bool:
        await world.graph.update_node(connector_id, CollectionNames.APPS.value, {"isActive": False})
        return True
    service._send_app_disabled_event = AsyncMock(side_effect=consumer)
    await service._switch_off(app, reason="refresh_token_invalid")
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    assert service.graph_provider.failed
    assert (stored.get("isActive"), stored.get("isAuthenticated"), stored.get(REVOKED)) == (True, True, None), stored
    service._send_app_disabled_event.assert_not_awaited()


async def check_a_sign_in_between_mark_and_switch_off_keeps_it_signed_in(world: World) -> None:
    """A sign-in clears the mark after the strike wrote it and before the switch-off (a removed property on Neo4j and PostgreSQL, a
    stored null on ArangoDB): the switch-off is refused in its statement, so the signed-in connector is not left off without a mark."""
    from unittest.mock import AsyncMock

    app = world.apps["off"]
    await world.set_off({POLICY: "hide", "authType": "OAUTH"})

    async def sign_in_lands() -> None:                        # the OAuth callback's write, racing the strike
        await world.graph.update_node(app, CollectionNames.APPS.value, {REVOKED: None, "isAuthenticated": True})
    service = _refresh_service(_BeforeSwitchOff(world.graph, sign_in_lands))
    service._send_app_disabled_event = AsyncMock(return_value=False)
    service._notify_switched_off = AsyncMock(return_value=True)
    assert await service._switch_off(app, reason="refresh_token_invalid") is False
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    assert (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED)) == (True, True, None), stored
    service._send_app_disabled_event.assert_not_awaited()     # a refused switch-off stops no sync
    service._notify_switched_off.assert_not_awaited()         # and tells no one it is off


async def check_a_failed_take_back_is_retried_by_the_scan(world: World) -> None:
    """A sign-in replaced the rejected credential, and the strike's take-back of its own mark failed while reads work. The next scan
    takes the mark back with the time it wrote, so the signed-in connector's records are not hidden a day later. A mark another
    strike wrote since is left alone, and so is this one once a switch-off of the new credential adopted it (isAuthenticated
    false): that connector is off and stays hidden until a sign-in clears the mark."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    app = world.apps["off"]
    await world.set_off({POLICY: "hide", "authType": "OAUTH", "isActive": True})
    for later in (None, "strike", "switch_off"):
        service = _refresh_service(_FailsTakeBack(world.graph))              # the mark lands; the take-back fails
        service.configuration_service = MagicMock()
        service.configuration_service.get_config = AsyncMock(return_value={"credentials": {"refresh_token": "new"}})
        with patch("app.connectors.core.base.token_service.token_refresh_service.get_epoch_timestamp_in_ms",
                   return_value=world.now - 25 * HOUR_MS):
            await service._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="old"))
        stored = await world.graph.get_document(app, CollectionNames.APPS.value)
        assert (stored.get("isAuthenticated"), stored.get(REVOKED)) == (True, world.now - 25 * HOUR_MS), stored
        if later == "strike":
            await world.graph.update_node(app, CollectionNames.APPS.value, {REVOKED: world.now - HOUR_MS})
        elif later == "switch_off":                                          # the new credential's strikes adopt the mark
            await world.graph.update_node(app, CollectionNames.APPS.value, {"isAuthenticated": False, "isActive": False})
        service.graph_provider = world.graph
        service._filter_authenticated_oauth_connectors = AsyncMock(return_value=[])
        with patch("app.connectors.core.base.token_service.token_refresh_service.notify_connector_permissions_changed",
                   new_callable=AsyncMock):
            await service._refresh_org_tokens(world.org)                     # the next scan
        stored = await world.graph.get_document(app, CollectionNames.APPS.value)
        assert stored.get(REVOKED) == {None: None, "strike": world.now - HOUR_MS, "switch_off": world.now - 25 * HOUR_MS}[later], stored
        assert service._marks_to_take_back == {}
        if later == "switch_off":
            hidden = await world.paths()
            assert hidden == dict.fromkeys(hidden, {"on"}), hidden
        await world.graph.update_node(app, CollectionNames.APPS.value, {REVOKED: None, "isAuthenticated": True, "isActive": True})


async def check_a_retried_on_clears_only_after_a_recorded_handoff(world: World) -> None:
    """The writes of toggle_connector_instance's turn-on, as the store runs them: the flip takes the next toggleSeq (an AQL
    double on ArangoDB), and a retried on clears the off marker only once that on recorded its handoff
    (``_clear_off_markers_of_a_handed_off_on``). Before the record the clear is refused and the records stay hidden; after it,
    the clear lands and the connector is served."""
    from app.connectors.api.router import _clear_off_markers_of_a_handed_off_on
    from app.connectors.core.constants import ConnectorStateKeys
    from app.services.graph_db.conditions import EQ, IS_TRUE, Cond

    class _Registry:                                        # the registry's conditional write, which is the store's
        async def update_connector_instance(self, *, connector_id: str, updates: dict, conditions: list, **_k: Any) -> bool:  # noqa: ANN401
            return await world.graph.update_node_fields_if(connector_id, CollectionNames.APPS.value, updates, conditions)

    app = world.apps["off"]
    await world.set_off({POLICY: "hide", ADMIN_OFF: world.now})
    seq = await world.graph.increment_node_field(app, CollectionNames.APPS.value, ConnectorStateKeys.TOGGLE_SEQ)
    assert await world.graph.update_node(app, CollectionNames.APPS.value, {"isActive": True})      # the flip, still publishing
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    import unittest.mock as mock
    with mock.patch("app.connectors.api.router.notify_connector_permissions_changed", new_callable=mock.AsyncMock):
        await _clear_off_markers_of_a_handed_off_on(_Registry(), app, stored, "u", world.org, is_admin=True)
        stored = await world.graph.get_document(app, CollectionNames.APPS.value)
        assert stored.get(ADMIN_OFF) == world.now, stored
        hidden = await world.paths()
        assert hidden == dict.fromkeys(hidden, {"on"}), hidden

        kept_on = [Cond(ConnectorStateKeys.TOGGLE_SEQ, EQ, seq), Cond("isActive", IS_TRUE)]
        assert await _Registry().update_connector_instance(
            connector_id=app, updates={ConnectorStateKeys.HANDED_OFF_SEQ: seq}, conditions=kept_on,
        )                                                   # the publish returned: the on records its handoff
        stored = await world.graph.get_document(app, CollectionNames.APPS.value)
        await _clear_off_markers_of_a_handed_off_on(_Registry(), app, stored, "u", world.org, is_admin=True)
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    assert stored.get(ADMIN_OFF) is None, stored
    served = await world.paths()
    assert served == dict.fromkeys(served, {"on", "off"}), served


async def check_a_take_back_between_mark_and_switch_off_leaves_it_on_and_struck_again(world: World) -> None:
    """Process A's queued take-back of the old credential's mark lands after process B's strike on the new credential found the
    mark (so B wrote none) and before B's switch-off. B's switch-off is refused: it sends no appDisabled, so the connector is
    not left off without a mark, and tells no one. The connector stays on and signed in, so every scan (one that lists only
    active connectors too) still strikes it, and B's next strike marks it and switches it off."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    app, t = world.apps["off"], world.now - 25 * HOUR_MS
    await world.set_off({POLICY: "hide", "authType": "OAUTH", "isActive": True})
    trs = "app.connectors.core.base.token_service.token_refresh_service"
    signed_in_again = {"credentials": {"refresh_token": "new"}}
    a = _refresh_service(_FailsTakeBack(world.graph))         # process A: the take-back of its own mark fails and is queued
    a.configuration_service = MagicMock()
    a.configuration_service.get_config = AsyncMock(return_value=signed_in_again)
    with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock), patch(f"{trs}.get_epoch_timestamp_in_ms", return_value=t):
        await a._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="old"))
    assert a._marks_to_take_back == {app: t}
    a.graph_provider = world.graph                            # the store answers A again

    async def a_retry_lands() -> None:
        with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock):
            await a._retry_mark_take_backs([{"_key": app, "orgId": world.org}])
    b = _refresh_service(_BeforeSwitchOff(world.graph, a_retry_lands))     # process B: the new credential is rejected too
    b.configuration_service = MagicMock()
    b.configuration_service.get_config = AsyncMock(return_value=signed_in_again)
    b._send_app_disabled_event = AsyncMock(return_value=True)
    b._notify_switched_off = AsyncMock(return_value=True)
    with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock):
        assert await b._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="new")) is False
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    assert (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED)) == (True, True, None), stored
    b._send_app_disabled_event.assert_not_awaited()
    b._notify_switched_off.assert_not_awaited()

    b.graph_provider = world.graph                            # B's next strike on the still-stored rejected credential
    with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock):
        assert await b._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="new")) is True
    stored = await world.graph.get_document(app, CollectionNames.APPS.value)
    assert stored.get("isAuthenticated") is False and isinstance(stored.get(REVOKED), (int, float)), stored
    b._send_app_disabled_event.assert_awaited_once()


class _Crash(BaseException):
    """A process dying: not an Exception, so no handler in the service swallows it."""


class _HookOn:
    """The store, except that ``hook`` runs once just before the first ``update_node_fields_if`` whose updates match ``when``."""

    def __init__(self, graph: Any, when: Any, hook: Any) -> None:  # noqa: ANN401
        self._g, self._when, self._hook = graph, when, hook

    def __getattr__(self, attr: str) -> Any:  # noqa: ANN401
        return getattr(self._g, attr)

    async def update_node_fields_if(self, key: str, collection: str, updates: dict, conditions: list, *a: Any, **k: Any) -> bool:  # noqa: ANN401
        if self._hook is not None and self._when(updates):
            hook, self._hook = self._hook, None
            await hook()
        return await self._g.update_node_fields_if(key, collection, updates, conditions, *a, **k)


def _striking_service(graph: Any) -> Any:  # noqa: ANN401
    """A process whose config store still holds the credential its strikes were counted against (``new``)."""
    from unittest.mock import AsyncMock, MagicMock

    service = _refresh_service(graph)
    service.configuration_service = MagicMock()
    service.configuration_service.get_config = AsyncMock(return_value={"credentials": {"refresh_token": "new"}})
    service._notify_switched_off = AsyncMock(return_value=True)
    return service


def _consumer(graph: Any, sent: list) -> Any:  # noqa: ANN401
    async def publish(connector_id: str, **_numbered: object) -> bool:
        sent.append(connector_id)
        await graph.update_node(connector_id, CollectionNames.APPS.value, {"isActive": False})   # the appDisabled consumer's write
        return True
    return publish


async def check_a_take_back_racing_a_whole_switch_off_never_leaves_it_off_without_a_mark(world: World, *, bus: bool, rounds: int = 20) -> None:
    """A take-back of a mark and another process's whole ``_switch_off`` under it, started together with random delays. Every
    round: the owner is told exactly when the connector was stopped (published or written directly), a told connector is off
    under its mark, an untold one is on and signed in, and it is never off without a mark."""
    import asyncio
    import os
    import random
    from unittest.mock import AsyncMock, patch

    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    seed = int.from_bytes(os.urandom(4), "big")
    rng = random.Random(seed)
    app, apps = world.apps["off"], CollectionNames.APPS.value
    trs = "app.connectors.core.base.token_service.token_refresh_service"
    await world.set_off({POLICY: "hide", "authType": "OAUTH", "isActive": True})
    for i in range(rounds):
        t = world.now - 25 * HOUR_MS - i
        await world.graph.update_node(app, apps, {REVOKED: t, "isAuthenticated": True, "isActive": True})
        a, b, sent = _striking_service(world.graph), _striking_service(world.graph), []
        b._send_app_disabled_event = AsyncMock(side_effect=_consumer(world.graph, sent)) if bus else AsyncMock(return_value=False)

        async def take_back(a: Any = a, t: int = t, d: float = rng.random() * 0.006) -> bool:  # noqa: ANN401
            await asyncio.sleep(d)
            return await a._unmark_credentials_revoked(app, t)

        async def switch_off(b: Any = b, d: float = rng.random() * 0.006) -> bool:  # noqa: ANN401
            await asyncio.sleep(d)
            with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock):
                return await b._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="new"))

        took, told = await asyncio.gather(take_back(), switch_off())
        stored = await world.graph.get_document(app, apps)
        state = (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED))
        context = (seed, i, bus, took, told, len(sent), state)
        assert not (state[2] is None and False in state[:2]), context           # never off without a mark
        if bus:
            assert bool(sent) == told, context
        if told:
            assert state[0] is False and state[1] is False and state[2] is not None, context
        else:
            assert state == (True, True, None) and took, context


async def check_a_sign_in_before_the_direct_write_leaves_it_on_and_tells_no_one(world: World) -> None:
    """Bus down: the switch-off statement lands, then a sign-in clears the mark before the direct isActive write. The write is
    refused under the mark; the connector stays on and signed in, its owner is not told, and no deauthenticated line is logged."""
    from unittest.mock import AsyncMock, patch

    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    app, apps = world.apps["off"], CollectionNames.APPS.value
    await world.set_off({POLICY: "hide", "authType": "OAUTH", "isActive": True, REVOKED: None})

    async def sign_in() -> None:
        await world.graph.update_node(app, apps, {REVOKED: None, "isAuthenticated": True})
    b = _striking_service(_HookOn(world.graph, lambda updates: updates.get("isActive") is False, sign_in))
    b._send_app_disabled_event = AsyncMock(return_value=False)
    trs = "app.connectors.core.base.token_service.token_refresh_service"
    with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock), patch(f"{trs}.log_deauthenticated") as deauthenticated:
        told = await b._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="new"))
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED)) == (True, True, None), stored
    assert told is False
    b._notify_switched_off.assert_not_awaited()
    deauthenticated.assert_not_called()


async def check_a_crash_between_the_statement_and_the_publish_is_finished_by_the_next_scan(world: World) -> None:
    """A process dies after the switch-off statement and before it turns the connector off: the connector is signed out under the
    mark but still on, and its owner was never told. A restarted process's scan finishes it (turns it off, publishes to stop the
    sync) and tells the owner."""
    from unittest.mock import AsyncMock, patch

    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    app, apps = world.apps["off"], CollectionNames.APPS.value
    trs = "app.connectors.core.base.token_service.token_refresh_service"
    await world.set_off({POLICY: "hide", "authType": "OAUTH", "isActive": True, REVOKED: None})
    async def die() -> None:
        raise _Crash
    b = _striking_service(_HookOn(world.graph, lambda updates: updates.get("isActive") is False, die))
    b._send_app_disabled_event = AsyncMock(return_value=True)
    try:
        with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock):
            await b._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="new"))
    except _Crash:
        pass
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive")) == (False, True) and stored.get(REVOKED) is not None, stored
    b._notify_switched_off.assert_not_awaited()

    restarted, sent = _striking_service(world.graph), []
    restarted._send_app_disabled_event = AsyncMock(side_effect=_consumer(world.graph, sent))
    restarted._filter_authenticated_oauth_connectors = AsyncMock(return_value=[])
    with patch(f"{trs}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await restarted._refresh_org_tokens(world.org)
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive")) == (False, False) and stored.get(REVOKED) is not None, stored
    assert sent == [app]
    restarted._notify_switched_off.assert_awaited_once_with(app)


async def check_a_reverted_off_restores_a_handoff_only_for_the_state_it_read(world: World) -> None:
    """``_revert_toggle`` on the store: with no toggle between the off's read and its number, the on it restores keeps its handoff;
    with one in between it does not; with one after the off's write, the revert is refused and changes nothing."""
    from app.connectors.api.router import _handed_off, _revert_toggle

    g, app, apps = world.graph, world.apps["off"], CollectionNames.APPS.value
    log = logging.getLogger("connector-off-twin")
    await world.set_off({POLICY: "hide", "isActive": True, ADMIN_OFF: None})

    async def an_on_handed_off() -> None:
        seq = await g.increment_node_field(app, apps, "toggleSeq")
        assert await g.update_node(app, apps, {"isActive": True, "handedOffSeq": seq, ADMIN_OFF: None})

    async def an_off(stamp: int) -> int:
        seq = await g.increment_node_field(app, apps, "toggleSeq")
        assert await g.update_node(app, apps, {"isActive": False, ADMIN_OFF: stamp, "updatedAtTimestamp": stamp})
        return seq

    await an_on_handed_off()                                  # nothing between the read and the number
    stored = await g.get_document(app, apps)
    stamp = get_epoch_timestamp_in_ms()
    seq = await an_off(stamp)
    assert await _revert_toggle(g, app, stored, "isActive", {ADMIN_OFF: stamp}, previous=True, written_at=stamp, logger=log, toggle_seq=seq)
    after = await g.get_document(app, apps)
    assert after["toggleSeq"] == seq + 1 and after.get("handedOffSeq") == seq + 1 and _handed_off(after), after

    await an_on_handed_off()                                  # another off and on between the read and the number
    stored = await g.get_document(app, apps)
    await an_off(get_epoch_timestamp_in_ms() - 5)
    await g.increment_node_field(app, apps, "toggleSeq")
    assert await g.update_node(app, apps, {"isActive": True, ADMIN_OFF: None})
    stamp = get_epoch_timestamp_in_ms() + 7
    seq = await an_off(stamp)
    assert await _revert_toggle(g, app, stored, "isActive", {ADMIN_OFF: stamp}, previous=True, written_at=stamp, logger=log, toggle_seq=seq)
    after = await g.get_document(app, apps)
    assert after["toggleSeq"] == seq + 1 and not _handed_off(after), after

    await an_on_handed_off()                                  # another toggle after the off's write
    stored = await g.get_document(app, apps)
    stamp = get_epoch_timestamp_in_ms() + 11
    seq = await an_off(stamp)
    later = await g.increment_node_field(app, apps, "toggleSeq")
    assert not await _revert_toggle(g, app, stored, "isActive", {ADMIN_OFF: stamp}, previous=True, written_at=stamp, logger=log, toggle_seq=seq)
    after = await g.get_document(app, apps)
    assert after["toggleSeq"] == later and after.get("isActive") is False and after.get(ADMIN_OFF) == stamp, after


def _unfinished(world: World) -> dict[str, Any]:
    return {POLICY: "hide", "authType": "OAUTH", "isActive": True, "isAuthenticated": False, REVOKED: world.now - HOUR_MS}


async def check_a_sign_in_between_the_scan_read_and_its_finish_stops_nothing(world: World) -> None:
    """Bus up. The scan reads an unfinished switch-off, then a sign-in lands before it finishes. The finish's write is refused (no
    mark, signed in), so nothing is published: no consumer stops the reconnected connector, and no one is told."""
    from unittest.mock import AsyncMock, patch

    app, apps = world.apps["off"], CollectionNames.APPS.value
    await world.set_off(_unfinished(world))

    async def sign_in() -> None:
        await world.graph.update_node(app, apps, {REVOKED: None, "isAuthenticated": True})
    scanner, sent = _striking_service(_HookOn(world.graph, lambda updates: updates.get("isActive") is False, sign_in)), []
    scanner._send_app_disabled_event = AsyncMock(side_effect=_consumer(world.graph, sent))
    scanner._filter_authenticated_oauth_connectors = AsyncMock(return_value=[])
    with patch("app.connectors.core.base.token_service.token_refresh_service.notify_connector_permissions_changed", new_callable=AsyncMock):
        await scanner._refresh_org_tokens(world.org)
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED)) == (True, True, None), stored
    assert sent == []
    scanner._notify_switched_off.assert_not_awaited()


async def check_a_lagging_consumer_hears_one_switch_off(world: World, *, scans: int = 3) -> None:
    """Bus up, but its consumer has not applied appDisabled yet (lag, or the consumer down). Scan after scan finds the same switch-off:
    the first finish turns the connector off, so it is published and its owner told once, not once per scan."""
    from unittest.mock import AsyncMock, patch

    app, apps = world.apps["off"], CollectionNames.APPS.value
    await world.set_off(_unfinished(world))
    scanner = _striking_service(world.graph)
    scanner._send_app_disabled_event = AsyncMock(return_value=True)  # taken by the bus, applied by no one
    scanner._filter_authenticated_oauth_connectors = AsyncMock(return_value=[])
    with patch("app.connectors.core.base.token_service.token_refresh_service.notify_connector_permissions_changed", new_callable=AsyncMock):
        for _ in range(scans):
            await scanner._refresh_org_tokens(world.org)
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive")) == (False, False) and stored.get(REVOKED) is not None, stored
    assert (scanner._send_app_disabled_event.await_count, scanner._notify_switched_off.await_count) == (1, 1)


async def check_two_scanners_finish_an_unfinished_switch_off_once(world: World, *, bus: bool, graph_b: Any = None) -> None:  # noqa: ANN401
    """Two processes (``graph_b``: the second one's own connection to the store) scan the same unfinished switch-off at once, and scan
    again while the consumer has not run (bus up: a stand-in that publishes and writes nothing). Only the scanner whose write turned
    the connector off publishes and tells its owner."""
    import asyncio
    from unittest.mock import AsyncMock, patch

    app, apps = world.apps["off"], CollectionNames.APPS.value
    await world.set_off(_unfinished(world))
    scanners = [_striking_service(world.graph), _striking_service(graph_b if graph_b is not None else world.graph)]
    for scanner in scanners:
        scanner._send_app_disabled_event = AsyncMock(return_value=bus)
        scanner._filter_authenticated_oauth_connectors = AsyncMock(return_value=[])
    with patch("app.connectors.core.base.token_service.token_refresh_service.notify_connector_permissions_changed", new_callable=AsyncMock):
        await asyncio.gather(*(scanner._refresh_org_tokens(world.org) for scanner in scanners))
        await asyncio.gather(*(scanner._refresh_org_tokens(world.org) for scanner in scanners))
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive")) == (False, False) and stored.get(REVOKED) is not None, stored
    assert sum(scanner._notify_switched_off.await_count for scanner in scanners) == 1
    assert sum(scanner._send_app_disabled_event.await_count for scanner in scanners) == 1


# The owed-notice marker (spelled out, as the gate's fields are): written with isActive false, removed once appDisabled and the
# owner notice are both out; a scan takes over one older than the lease.
PENDING = "switchOffNoticePendingAt"
_TRS = "app.connectors.core.base.token_service.token_refresh_service"


async def _switched_off_by_a_process_that_dies_at_the_publish(world: World) -> int:
    """A strike's whole switch-off, by a process that dies as it publishes appDisabled: the off write landed with its marker, and
    nothing was sent or told. Answers the marker."""
    from unittest.mock import AsyncMock, patch

    from app.connectors.core.base.token_service.token_refresh_service import (
        RejectedCredential,
    )

    app, apps = world.apps["off"], CollectionNames.APPS.value
    await world.set_off({POLICY: "hide", "authType": "OAUTH", "isActive": True, REVOKED: None, "toggleSeq": 3})
    b = _striking_service(world.graph)

    async def die(_connector_id: str, **_numbered: object) -> bool:
        raise _Crash
    b._send_app_disabled_event = AsyncMock(side_effect=die)
    with contextlib.suppress(_Crash), patch(f"{_TRS}.notify_connector_permissions_changed", new_callable=AsyncMock):
        await b._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="new"))
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive")) == (False, False) and stored.get(REVOKED) is not None, stored
    assert isinstance(stored.get(PENDING), (int, float)), stored
    b._notify_switched_off.assert_not_awaited()
    return int(stored[PENDING])


def _scanner(graph: Any, *, sent: list | None = None, told: Any = True) -> Any:  # noqa: ANN401
    from unittest.mock import AsyncMock

    scanner = _striking_service(graph)
    scanner._send_app_disabled_event = AsyncMock(side_effect=_consumer(graph, sent)) if sent is not None else AsyncMock(return_value=True)
    scanner._notify_switched_off = AsyncMock(side_effect=told) if isinstance(told, list) else AsyncMock(return_value=told)
    scanner._filter_authenticated_oauth_connectors = AsyncMock(return_value=[])
    return scanner


async def _scan_at(world: World, clock: int, *scanners: Any) -> None:  # noqa: ANN401
    import asyncio
    from unittest.mock import AsyncMock, patch

    with patch(f"{_TRS}.notify_connector_permissions_changed", new_callable=AsyncMock), patch(f"{_TRS}.get_epoch_timestamp_in_ms", return_value=clock):
        await asyncio.gather(*(scanner._refresh_org_tokens(world.org) for scanner in scanners))


async def check_a_switch_off_whose_process_died_at_the_publish_is_told_by_a_later_scan(world: World) -> None:
    """The off write lands and the process dies as it publishes: the connector is off, its sync was never told to stop and its
    owner never told. A restarted process's scan leaves it to its sender for the lease, then sends one appDisabled with the stored
    toggle and one notice, and removes the marker; a later scan sends nothing."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        SWITCH_OFF_NOTICE_LEASE_MS,
    )

    app, apps = world.apps["off"], CollectionNames.APPS.value
    pending = await _switched_off_by_a_process_that_dies_at_the_publish(world)
    sent: list = []
    restarted = _scanner(world.graph, sent=sent)
    await _scan_at(world, pending + SWITCH_OFF_NOTICE_LEASE_MS - 1, restarted)
    assert sent == []
    await _scan_at(world, pending + SWITCH_OFF_NOTICE_LEASE_MS, restarted)
    await _scan_at(world, pending + 2 * SWITCH_OFF_NOTICE_LEASE_MS + 1, restarted)
    assert sent == [app]
    restarted._send_app_disabled_event.assert_awaited_once_with(app, toggle_seq=3)
    restarted._notify_switched_off.assert_awaited_once_with(app)
    stored = await world.graph.get_document(app, apps)
    assert PENDING not in stored and (stored.get("isAuthenticated"), stored.get("isActive")) == (False, False), stored


async def check_a_sign_in_between_the_stop_and_the_scan_gets_no_late_notice(world: World) -> None:
    """The off write lands and the process dies; the owner signs in before any scan. The sign-in's write (the registry's, as both
    sign-in routes make it) removes the marker in its statement, so no scan sends an event or a notice."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        SWITCH_OFF_NOTICE_LEASE_MS,
    )
    from app.connectors.core.registry.connector_registry import (
        ConnectorRegistry,
    )

    app, apps = world.apps["off"], CollectionNames.APPS.value
    pending = await _switched_off_by_a_process_that_dies_at_the_publish(world)
    registry = ConnectorRegistry.__new__(ConnectorRegistry)
    registry.logger, registry._graph_provider, registry._collection_name = logging.getLogger("connector-off-twin"), world.graph, apps
    assert await registry.update_connector_instance(
        connector_id=app, updates={"isAuthenticated": True, REVOKED: None}, user_id=world.user_id, org_id=world.org, is_admin=True,
        unset=(PENDING,),
    )
    stored = await world.graph.get_document(app, apps)
    assert PENDING not in stored and stored.get("isAuthenticated") is True, stored
    scanner = _scanner(world.graph)
    await _scan_at(world, pending + SWITCH_OFF_NOTICE_LEASE_MS, scanner)
    scanner._send_app_disabled_event.assert_not_awaited()
    scanner._notify_switched_off.assert_not_awaited()
    stored = await world.graph.get_document(app, apps)
    assert (stored.get("isAuthenticated"), stored.get("isActive"), stored.get(REVOKED)) == (True, False, None), stored


async def check_two_scanners_tell_an_owed_switch_off_once(world: World, *, graph_b: Any = None) -> None:  # noqa: ANN401
    """Two processes (``graph_b``: the second one's own connection) scan the same owed notice past its lease at once, and again:
    the marker moves by compare-and-set, so one of them sends the event and the notice."""
    from app.connectors.core.base.token_service.token_refresh_service import (
        SWITCH_OFF_NOTICE_LEASE_MS,
    )

    app, apps = world.apps["off"], CollectionNames.APPS.value
    pending = await _switched_off_by_a_process_that_dies_at_the_publish(world)
    scanners = [_scanner(world.graph), _scanner(graph_b if graph_b is not None else world.graph)]
    await _scan_at(world, pending + SWITCH_OFF_NOTICE_LEASE_MS, *scanners)
    await _scan_at(world, pending + 3 * SWITCH_OFF_NOTICE_LEASE_MS, *scanners)
    assert sum(s._send_app_disabled_event.await_count for s in scanners) == 1
    assert sum(s._notify_switched_off.await_count for s in scanners) == 1
    assert PENDING not in await world.graph.get_document(app, apps)


async def check_a_failed_notice_keeps_the_marker_for_the_next_scan(world: World) -> None:
    """The switch-off sends its event but its owner notice fails: the marker stays, and a scan past the lease tells the owner and
    removes it."""
    from unittest.mock import AsyncMock, patch

    from app.connectors.core.base.token_service.token_refresh_service import (
        SWITCH_OFF_NOTICE_LEASE_MS,
        RejectedCredential,
    )

    app, apps = world.apps["off"], CollectionNames.APPS.value
    await world.set_off({POLICY: "hide", "authType": "OAUTH", "isActive": True, REVOKED: None})
    b = _striking_service(world.graph)
    b._send_app_disabled_event = AsyncMock(return_value=True)
    b._notify_switched_off = AsyncMock(return_value=False)
    with patch(f"{_TRS}.notify_connector_permissions_changed", new_callable=AsyncMock):
        assert await b._switch_off(app, reason="refresh_token_invalid", rejected=RejectedCredential(refresh_token="new")) is False
    pending = (await world.graph.get_document(app, apps)).get(PENDING)
    assert isinstance(pending, (int, float))
    scanner = _scanner(world.graph)
    await _scan_at(world, int(pending) + SWITCH_OFF_NOTICE_LEASE_MS, scanner)
    scanner._notify_switched_off.assert_awaited_once_with(app)
    assert PENDING not in await world.graph.get_document(app, apps)
