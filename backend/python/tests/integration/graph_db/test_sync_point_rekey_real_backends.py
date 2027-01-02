"""WP87-FU-4b: the ``SECRET_KEY`` rotation's sync-point step against a real Neo4j and a real ArangoDB.

RB-1 ``list_sync_points`` gives one org's sync points in ``syncPointKey`` order, a page at a time after a cursor,
     and never another org's.
RB-2 the step counts sealed delta links by key, reseals them under the current key with the provider's
     compare-and-set, and a connector reading under the new key alone gets every link back; a compare-and-set on
     a value that changed is refused.
RB-3 a field written as None is removed on every store, so it reads back absent (``sync_point_contract.py``).

The PostgreSQL store's case is in ``postgres/test_records.py``. Runs on Neo4j and ArangoDB (backend-matrix).
Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import secrets
import uuid
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.sync_point.rekey import rekey
from app.core.org_context import for_org
from app.utils.encryption.encryption_service import EncryptionService
from tests.integration.graph_db.sync_point_contract import (
    assert_a_begin_taken_over_before_it_reads_back_stops_as_lost,
    assert_a_create_and_an_upsert_racing_on_a_missing_point_leave_one_point,
    assert_a_first_begin_that_meets_a_request_mark_claims_it,
    assert_a_full_sync_prep_keeps_a_lasting_sync_point,
    assert_a_gap_sample_is_saved_and_read_back,
    assert_a_null_clears_a_sync_point_field,
    assert_a_repository_a_released_version_refused_for_its_size_is_listed_as_owed,
    assert_every_kind_of_note_is_stored,
    assert_exactly_one_concurrent_creator_wins,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.neo4j_values import refused_by_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "sync_point_rekey_it"
SYNC_POINTS = CollectionNames.SYNC_POINTS.value

logger = logging.getLogger("sync-point-rekey-it")


def _hashed(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield provider, uuid.uuid4().hex[:10]


async def _write(provider: IGraphDBProvider, org: str, key: str, data: dict) -> str:
    full = f"{org}/{key}"
    with for_org(org, job="test"):
        await provider.upsert_sync_point(full, {"orgId": org, "syncPointKey": full, **data}, SYNC_POINTS)
    return full


async def test_rb1_one_orgs_sync_points_page_in_key_order(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org, other = f"{run}-org", f"{run}-other"
    for key in ("c", "a", "e", "b", "d"):
        await _write(provider, org, key, {"cursor": key})
    await _write(provider, other, "a", {"cursor": "x"})
    try:
        with for_org(org, job="test"):
            first = await provider.list_sync_points(org, SYNC_POINTS, limit=2)
            rest = await provider.list_sync_points(org, SYNC_POINTS, after_key=first[-1]["syncPointKey"], limit=10)
        assert [d["cursor"] for d in first + rest] == ["a", "b", "c", "d", "e"]
        assert all(d["orgId"] == org for d in first + rest)
    finally:
        for key in ("a", "b", "c", "d", "e"):
            await provider.remove_sync_point(f"{org}/{key}", SYNC_POINTS)
        await provider.remove_sync_point(f"{other}/a", SYNC_POINTS)


async def test_rb2_the_step_reseals_delta_links_through_the_provider(
    graph: tuple[IGraphDBProvider, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, run = graph
    old, new = secrets.token_hex(32), secrets.token_hex(32)
    monkeypatch.setenv("SECRET_KEY", new)
    monkeypatch.setenv("SECRET_KEY_PREVIOUS", old)
    monkeypatch.delenv("SECRET_KEY_NEXT", raising=False)
    monkeypatch.setattr(EncryptionService, "_instance", None)
    ring = EncryptionService.get_instance("aes-256-gcm", _hashed(new), logger)
    sealing = EncryptionService("aes-256-gcm", _hashed(old), logger)
    org = f"{run}-org"
    keys = [
        await _write(provider, org, f"drive-{i}", {"deltaLink": sealing.encrypt(f"https://graph.example/{i}"), "deltaLink_encrypted": True})
        for i in range(3)
    ]
    keys.append(await _write(provider, org, "plain", {"cursor": "c"}))

    async def only_this_org(_graph: IGraphDBProvider) -> list[str]:
        return [org]

    try:
        dry = await rekey(provider, ring, apply=False, page=2, orgs=only_this_org)
        assert (dry.total, dry.previous, dry.current, dry.unreadable) == (3, 3, 0, 0)
        applied = await rekey(provider, ring, apply=True, page=2, orgs=only_this_org)
        assert (applied.moved, applied.current, applied.previous) == (3, 3, 0)
        after = await rekey(provider, ring, apply=False, orgs=only_this_org)
        assert (after.current, after.previous) == (3, 0)
        # The ring writes under the new secret's HKDF key on a hardened install, not its SHA-256 key.
        retired = EncryptionService("aes-256-gcm", ring.secret_key, logger)
        with for_org(org, job="test"):
            points = await provider.list_sync_points(org, SYNC_POINTS)
            sealed = {p["syncPointKey"]: p["deltaLink"] for p in points if p.get("deltaLink_encrypted") is True}
            assert {k: retired.decrypt(v) for k, v in sealed.items()} == {
                f"{org}/drive-{i}": f"https://graph.example/{i}" for i in range(3)
            }
            assert not await provider.update_sync_point_if(
                keys[0], {"deltaLink": "a value it no longer holds"}, {"deltaLink": "x"}, SYNC_POINTS
            )
    finally:
        for key in keys:
            await provider.remove_sync_point(key, SYNC_POINTS)
        EncryptionService._instance = None  # pyright: ignore[reportPrivateUsage]


async def test_rb3_a_field_written_as_none_reads_back_absent(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org = f"{run}-org"
    key = f"{org}/cleared"
    with for_org(org, job="test"):
        try:
            await assert_a_null_clears_a_sync_point_field(provider, key)
        finally:
            await provider.remove_sync_point(key, SYNC_POINTS)


async def test_every_kind_of_note_a_connector_keeps_is_stored(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    with for_org(f"{run}-org", job="test"):
        await assert_every_kind_of_note_is_stored(provider, f"{run}-org/noted")


@pytest.mark.parametrize("graph", ["neo4j"], indirect=True)
async def test_neo4j_refuses_what_the_unit_tests_stand_ins_refuse(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    key, wrong = f"{run}-org/values", []
    values = [1, 1.5, "a", True, None, [], [1, 2], [1, 2.5], ["a", "b"], [True, False], ("a",), [1, "a"], [1, None], [None], ["a", None],
              [1, True], {"a": 1}, {}, [[1]], [{"a": 1}]]
    with for_org(f"{run}-org", job="test"):
        try:
            for value in values:
                try:
                    await provider.upsert_sync_point(key, {"value": value}, SYNC_POINTS)
                    refused = False
                except Exception as exc:
                    assert "propert" in str(exc).lower(), exc  # it is the value that was refused
                    refused = True
                if refused is not (refused_by_neo4j(value) is not None):
                    wrong.append((value, refused))
        finally:
            await provider.remove_sync_point(key, SYNC_POINTS)
    assert not wrong, f"(value, whether Neo4j refused it): {wrong}"


async def test_of_concurrent_first_claims_of_a_sync_point_exactly_one_creates_it(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org = f"{run}-org"
    key = f"{org}/claimed"
    with for_org(org, job="test"):
        try:
            await assert_exactly_one_concurrent_creator_wins(provider, key)
        finally:
            await provider.remove_sync_point(key, SYNC_POINTS)


async def test_a_create_and_an_upsert_racing_on_a_missing_sync_point_leave_one_point(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org = f"{run}-org"
    with for_org(org, job="test"):
        await assert_a_create_and_an_upsert_racing_on_a_missing_point_leave_one_point(provider, f"{org}/racing")


@pytest.mark.parametrize("marked", [False, True], ids=["no-state", "marked-state"])
async def test_a_build_begun_and_taken_over_before_it_reads_back_stops_as_lost_not_with_the_takers_generation(
        graph: tuple[IGraphDBProvider, str], marked: bool) -> None:
    """The closing read of ``BuildStateStore.begin`` must be the owner's own claim: with two owners at one generation, the older
    one's writes are not ordered under the newer one's."""
    provider, run = graph
    org, connector, group = f"{run}-org", f"{run}-conn", f"{run}-group"
    with for_org(org, job="test"):
        try:
            await assert_a_begin_taken_over_before_it_reads_back_stops_as_lost(provider, org, connector, group, marked=marked)
        finally:
            await provider.remove_sync_point(f"{group}/code-edge-build", SYNC_POINTS)


async def test_a_repository_a_released_version_refused_for_its_size_is_listed_as_owed(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org = f"{run}-org"
    with for_org(org, job="test"):
        await assert_a_repository_a_released_version_refused_for_its_size_is_listed_as_owed(provider, org, f"{run}-conn", f"{run}-group")


async def test_a_first_begin_that_meets_a_request_mark_claims_it(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org, group = f"{run}-org", f"{run}-mgroup"
    with for_org(org, job="test"):
        try:
            await assert_a_first_begin_that_meets_a_request_mark_claims_it(provider, org, f"{run}-conn", group)
        finally:
            await provider.remove_sync_point(f"{group}/code-edge-build", SYNC_POINTS)


async def test_a_gap_sample_is_saved_and_read_back(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org, group = f"{run}-org", f"{run}-ggroup"
    with for_org(org, job="test"):
        try:
            await assert_a_gap_sample_is_saved_and_read_back(provider, org, f"{run}-conn", group)
        finally:
            await provider.remove_sync_point(f"{group}/code-edge-build", SYNC_POINTS)


async def test_create_if_absent_is_refused_where_a_merge_needs_a_unique_constraint_that_is_missing(graph: tuple[IGraphDBProvider, str]) -> None:
    """MERGE is atomic only on the constraint; ``ensure_schema`` leaves it out while other sync points share a key. ArangoDB has no
    such dependency (its key is the primary key), so the case is Neo4j's."""
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    provider, run = graph
    if not isinstance(provider, Neo4jProvider):
        assert await provider.create_sync_point_if_absent(f"{run}-org/c", {"a": 1}, SYNC_POINTS)
        with for_org(f"{run}-org", job="test"):
            await provider.remove_sync_point(f"{run}-org/c", SYNC_POINTS)
        return
    await provider.client.execute_query("DROP CONSTRAINT syncpoint_key_unique IF EXISTS")
    try:
        with pytest.raises(NotImplementedError):
            await provider.create_sync_point_if_absent(f"{run}-org/nc", {"a": 1}, SYNC_POINTS)
    finally:
        await provider.client.execute_query(
            "CREATE CONSTRAINT syncpoint_key_unique IF NOT EXISTS FOR (n:SyncPoint) REQUIRE n.syncPointKey IS UNIQUE")


async def test_a_full_sync_prep_keeps_a_sync_point_stored_to_last(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, run = graph
    org = f"{run}-org"
    connector_id = f"{run}-conn"
    with for_org(org, job="test"):
        try:
            await assert_a_full_sync_prep_keeps_a_lasting_sync_point(provider, org, connector_id)
        finally:
            for key in (f"{connector_id}/reset", f"{connector_id}/lasting", f"{connector_id}-other/reset"):
                await provider.remove_sync_point(key, SYNC_POINTS)
