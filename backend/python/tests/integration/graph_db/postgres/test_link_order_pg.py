"""Order-independent links on PostgreSQL: the cases of ``link_order_support``, and the save path end to end."""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor import link_phase2
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import peek
from app.models.entities import (
    RecordType,
    RelatedExternalRecord,
    TicketRecord,
    WebpageRecord,
)
from tests.integration.graph_db import link_order_support as cases
from tests.integration.test_soft_delete_e2e import _Producer
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

log = logging.getLogger("link-order-it")


@pytest.fixture
async def make_store(pg_provider, pg_db, org_ctx) -> AsyncIterator[Callable[[], Awaitable[cases.LinkStore]]]:
    made: list[str] = []
    held: list = []

    async def edges(org_id: str, ids: list[str]) -> list[tuple[str, str]]:
        with contextlib.ExitStack() as scope:
            if getattr(peek(), "org_id", None) != org_id:
                scope.enter_context(org_ctx(org_id))
            rows = await pg_db.run(lambda tx: tx.fetch(
                "SELECT from_id, to_id FROM graph.edges WHERE org_id = $1 AND coll = 'nodeRelations' AND from_coll = 'records' "
                "AND from_id = ANY($2::text[]) AND ekey = $3 AND doc->>'matchedBy' IN ('url', 'key')",
                org_id, ids, cases.LINKED_TO))
        return [(r["from_id"], r["to_id"]) for r in rows]

    async def purge(_org_id: str, _ids: list[str]) -> None:
        return None

    async def key_edges(org_id: str, rid: str) -> list:
        # xmin moves with every write of the row, an update that sets the same values included.
        rows = await pg_db.run(lambda tx: tx.fetch(
            "SELECT ctid::text AS c, xmin::text AS x, to_id, ekey FROM graph.edges WHERE org_id = $1 AND coll = 'linkRefs' "
            "AND from_coll = 'records' AND from_id = $2 ORDER BY to_id, ekey", org_id, rid))
        return [(r["to_id"], r["ekey"], r["c"], r["x"]) for r in rows]

    async def make() -> cases.LinkStore:
        org = uuid.uuid4().hex[:24]  # the store holds an org id of the platform's shape
        made.append(org)
        # The reconciler finds an org's owed work through the org's node, as on a real install.
        with org_ctx(org):
            await pg_db.run(lambda tx: tx.execute(
                "INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'organizations', $1, $2::jsonb)",
                org, json.dumps({"id": org, "isActive": True})), write=True)
        # Bound for the rest of the calling task (a test, or one world of the concurrent case), which ends with it.
        scope = org_ctx(org)
        scope.__enter__()
        held.append(scope)
        return cases.LinkStore(pg_provider, org, edges, purge, key_edges)

    try:
        yield make
    finally:
        for scope in held:
            # Each was bound in its task's context, which has ended; there is nothing left to reset.
            with contextlib.suppress(ValueError):
                scope.__exit__(None, None, None)
        for org in made:
            with org_ctx(org):
                await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
                await pg_db.run(lambda tx, o=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


async def test_an_issue_and_the_page_it_pastes_join_in_either_order(make_store) -> None:
    await cases.case_both_orders_join(await make_store())


async def test_each_phase_two_reading_before_the_other_save_commits_still_joins(make_store) -> None:
    await cases.case_forced_worst_case(await make_store())


async def test_a_trashed_target_hands_over_to_the_next_and_a_restore_takes_it_back(make_store) -> None:
    await cases.case_soft_delete_hands_over_and_restore_rejoins(await make_store())


async def test_a_deleted_connectors_target_hands_over_to_the_next(make_store) -> None:
    await cases.case_a_connector_delete_hands_over_to_the_next_target(await make_store())


async def test_saves_whose_phase_two_never_ran_are_repaired_by_the_lanes(make_store) -> None:
    await cases.case_crash_is_repaired_by_the_lanes(await make_store())


async def test_a_save_waiting_on_a_materialise_that_removes_the_state_keeps_its_reference(make_store) -> None:
    await cases.case_state_removal_races_a_save_that_recreates_it(await make_store())


async def test_a_probe_finishing_while_a_soft_delete_holds_its_key_keeps_the_new_token(make_store) -> None:
    await cases.case_probe_finish_keeps_a_token_set_while_it_waited(await make_store())


async def test_a_target_joining_a_holder_writes_no_field_of_the_holder(make_store) -> None:
    await cases.case_probe_materialise_writes_no_record_field(await make_store())


async def test_every_form_of_a_page_address_joins_the_page(make_store) -> None:
    await cases.case_every_form_of_a_page_address_joins(await make_store())


async def test_a_short_link_of_a_root_or_custom_context_site_joins_the_page(make_store) -> None:
    await cases.case_short_links_of_a_root_or_custom_context_join(await make_store())


async def test_a_stale_copy_upserted_after_a_newer_save_keeps_its_link_digest(make_store) -> None:
    await cases.case_a_stale_copy_keeps_the_newer_link_digest(await make_store())


async def test_a_save_from_a_stale_copy_keeps_the_address_it_wrote(make_store) -> None:
    await cases.case_a_save_from_a_stale_copy_keeps_its_own_address(await make_store())


async def test_a_save_from_a_stale_copy_keeps_the_references_it_wrote(make_store) -> None:
    await cases.case_a_save_from_a_stale_copy_keeps_its_own_references(await make_store())


async def test_an_unchanged_save_owes_no_work_and_rewrites_no_link_edge(make_store) -> None:
    await cases.case_an_unchanged_save_owes_and_rewrites_nothing(await make_store())


async def test_a_bare_key_one_site_holds_twice_joins_that_sites_first_copy(make_store) -> None:
    await cases.case_a_bare_key_one_site_holds_twice_joins_its_first_copy(await make_store())


async def test_the_backfill_takes_no_reference_from_a_link_child_trashed_on_its_own(make_store) -> None:
    await cases.case_the_backfill_skips_a_link_child_trashed_on_its_own(await make_store())


async def test_a_holder_trashed_with_its_link_children_keeps_both_links_after_restore(make_store) -> None:
    await cases.case_a_holder_trashed_with_its_children_keeps_both_links_after_restore(await make_store())


async def test_a_trashed_holder_gets_no_reference_from_a_child_trashed_in_another_batch(make_store) -> None:
    await cases.case_a_trashed_holder_gets_no_reference_from_a_child_trashed_in_another_batch(await make_store())


async def test_a_record_an_older_build_moved_is_keyed_at_its_new_address(make_store) -> None:
    await cases.case_a_record_an_older_build_moved_is_keyed_at_its_new_address(await make_store())


async def test_a_run_start_after_an_older_builds_run_walks_from_the_last_stamped_start(make_store) -> None:
    await cases.case_a_run_start_after_an_older_builds_run_walks_from_the_last_stamped_start(await make_store())


async def test_a_holder_an_older_build_resaved_owes_its_connector_a_full_sync(make_store) -> None:
    await cases.case_a_holder_an_older_build_resaved_owes_its_connector_a_full_sync(await make_store())


async def test_two_hundred_overlapping_worlds_all_join(make_store) -> None:
    await cases.case_concurrent_worlds(make_store)


# -- the save path ---------------------------------------------------------------------------------------------------
SITE = "https://acme.atlassian.net"
PASTED = f"{SITE}/wiki/spaces/ENG/pages/4242/Old+title?focusedCommentId=7"


async def test_an_issue_saved_before_the_page_it_pastes_gets_the_edge(
    make_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = await make_store()
    processor = DataSourceEntitiesProcessor(log, GraphDataStore(log, store.graph), InMemoryConfigService())
    processor.messaging_producer = _Producer()
    processor.org_id = store.org_id
    monkeypatch.setattr(processor_module, "notify_kb_records_changed", AsyncMock())
    monkeypatch.setattr(link_phase2, "MAX_LINK_PHASE2_SECONDS", 600)
    issue = TicketRecord(
        id=store.rid("issue"), org_id=store.org_id, record_name="PA-1718", record_type=RecordType.TICKET,
        external_record_id=f"jira-{store.run}", version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA,
        connector_id=f"jira-{store.run}", mime_type=MimeTypes.BLOCKS.value, weburl=f"{SITE}/browse/PA-1718",
        related_external_records=[RelatedExternalRecord(
            external_record_id=PASTED, record_type=RecordType.WEBPAGE, relation_type=cases.LINKED_TO, weburl=PASTED)],
    )
    page = WebpageRecord(
        id=store.rid("page"), org_id=store.org_id, record_name="Release plan", record_type=RecordType.CONFLUENCE_PAGE,
        external_record_id=f"conf-{store.run}", version=1, origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.CONFLUENCE, connector_id=f"conf-{store.run}", mime_type=MimeTypes.HTML.value,
        weburl=cases.WIKI,
    )

    await processor.on_new_records([(issue, [])])
    assert await store.address_edges([issue.id]) == []
    await processor.on_new_records([(page, [])])

    assert await store.address_edges([issue.id]) == [(issue.id, page.id)]


# -- org scope -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("name", "args", "kwargs"), [
    ("replace_record_refs", ("org-x", [{"id": "r", "part": "sync", "refs": [], "digest": "d"}], "t", 1), {}),
    ("attach_link_keys", ("org-x", [{"id": "r", "keys": [], "dependent": False, "origin": None, "digest": "d"}], "t", 1), {}),
    ("set_link_eligibility", ("org-x", ["r"], "t", 1), {"live": False}),
    ("materialise_links", ("org-x", {"r": None}), {}),
    ("link_referrers", ("org-x", "k", None, 10), {}),
    ("link_key_states", ("org-x", ["k"]), {}),
    ("finish_key_probe", ("org-x", "k", "t", None), {}),
    ("link_backfill_page", ("org-x", None, 10), {}),
])
async def test_a_link_call_without_an_org_fails_instead_of_answering_empty(pg_provider, name, args, kwargs) -> None:
    from app.core.org_context import MissingOrgContext

    with pytest.raises(MissingOrgContext):
        await getattr(pg_provider, name)(*args, **kwargs)


async def test_the_reconciler_finds_and_finishes_owed_work_from_an_empty_context(make_store) -> None:
    import asyncio
    import contextvars

    from app.connectors.core.base.data_processor.link_jobs import LinkReconciler
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    store = await make_store()
    await store.save("issue", f"{SITE}/browse/PA-7", [cases.WIKI], phase2=False)
    await store.save("page", cases.WIKI, phase2=False)
    assert await store.links() == set()

    reconciler = LinkReconciler(store.graph, log, clock_ms=get_epoch_timestamp_in_ms)
    for _ in range(3):
        await asyncio.create_task(reconciler.run_dirty_lanes_once(grace_ms=0), context=contextvars.Context())

    assert await store.links() == {("issue", "page")}
    assert await store.owed() == ([], [])


async def test_link_writes_log_no_change_for_the_projection(make_store) -> None:
    """Link keys, link states, their edges and a record's link digests are not projected: writing them logs no change,
    so the projection does not re-read the record for them."""
    import os

    import asyncpg

    store = await make_store()
    await store.save("issue", f"{SITE}/browse/PA-8", [cases.WIKI], phase2=False)
    await store.save("page", cases.WIKI, phase2=False)

    async def logged() -> int:
        con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            return await con.fetchval("SELECT count(*) FROM kg.graph_changes WHERE org_id = $1", store.org_id)
        finally:
            await con.close()

    before = await logged()
    issue, page = store.rid("issue"), store.rid("page")
    await store.graph.replace_record_refs(store.org_id, [{"id": issue, "part": "sync", "refs": [], "digest": "x"}], "t", 1)
    await store.graph.attach_link_keys(
        store.org_id, [{"id": page, "keys": [], "dependent": False, "origin": None, "digest": "y"}], "t", 1)
    await store.graph.finish_key_probe(store.org_id, "missing-key", None, None)

    assert await logged() == before
