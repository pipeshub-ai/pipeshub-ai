"""``stale_record_writes_contract`` against a real Neo4j and a real ArangoDB.

Requires the graph stack from
deployment/docker-compose/integration/docker-compose.integration.graph-db.yml (NEO4J_IT_URI,
NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD; the defaults match it).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import pytest
from neo4j.exceptions import TransientError

from app.services.graph_db.arango.arango_http_client import ArangoQueryError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from tests.integration.graph_db.stale_record_writes_contract import (
    logger,
    test_a_batch_and_a_delete_of_its_records_at_once_both_finish,  # noqa: F401
    test_a_batch_that_meets_a_writer_holding_its_rows_in_the_other_order_keeps_its_write,  # noqa: F401
    test_a_content_save_with_another_checksum_under_the_same_revision_is_new_content,  # noqa: F401
    test_a_metadata_save_does_not_name_content_that_was_not_indexed,  # noqa: F401
    test_a_metadata_save_stores_a_revision_that_brings_no_other_content,  # noqa: F401
    test_a_permission_save_that_restores_the_links_keeps_the_stored_content_identity,  # noqa: F401
    test_a_record_a_save_holds_as_present_is_not_deleted_under_it,  # noqa: F401
    test_a_record_in_the_trash_that_is_sent_again_under_a_new_id_is_locked,  # noqa: F401
    test_a_record_read_before_a_replace_keeps_the_new_content_fields,  # noqa: F401 -- collected here
    test_a_row_a_save_only_read_is_not_committed_over_a_change,  # noqa: F401
    test_a_row_read_for_a_save_cannot_be_changed_before_the_commit,  # noqa: F401
    test_a_save_run_again_takes_what_is_stored_then_not_what_its_first_try_took,  # noqa: F401
    test_a_save_takes_nothing_from_the_row_of_another_org,  # noqa: F401
    test_a_save_that_cannot_keep_the_stored_content_fails_and_writes_nothing,  # noqa: F401
    test_a_save_that_cannot_name_the_records_org_is_refused,  # noqa: F401
    test_a_save_that_loses_a_write_conflict_is_run_again,  # noqa: F401
    test_a_save_with_no_org_bound_reads_under_its_processors_org,  # noqa: F401
    test_a_save_works_in_the_default_mode_with_its_org_bound,  # noqa: F401
    test_a_write_committed_after_the_first_read_of_a_save_is_kept,  # noqa: F401
    test_an_item_moved_edited_and_reshared_keeps_its_content_identity_until_the_content_is_saved,  # noqa: F401
    test_another_writers_change_is_never_lost_to_a_save,  # noqa: F401
    test_no_call_to_storage_or_the_broker_is_made_while_a_move_holds_its_row_locks,  # noqa: F401
    test_the_content_save_is_not_held_to_the_outcome_the_earlier_saves_carried,  # noqa: F401
    test_the_earlier_saves_store_no_mark_of_content_where_none_is_stored_yet,  # noqa: F401
    test_the_later_of_two_changes_to_the_same_thing_is_written,  # noqa: F401
    test_the_row_lock_writes_nothing_and_takes_only_the_rows_of_the_org_given,  # noqa: F401
    test_the_saved_access_lists_are_dropped_once_the_old_folder_no_longer_reaches_the_item,  # noqa: F401
    test_two_changes_made_from_the_same_read_are_both_kept,  # noqa: F401
)
from tests.integration.real_graph import (
    ARANGO_PASSWORD,
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]


@pytest.fixture(scope="module")
def arango_database() -> Iterator[SimpleNamespace]:
    """A database of this run's own: two checkouts can have different schemas, and two runs must not share one. An ArangoDB
    case asks for it and marks it ``created``: a run of the Neo4j cases alone never calls ArangoDB."""
    database = SimpleNamespace(name=f"stale_record_writes_{uuid.uuid4().hex[:8]}", created=False)
    yield database
    url = it_backends.configured("ARANGO_IT_URL")
    if database.created and url:
        answer = httpx.delete(
            f"{url}/_db/_system/_api/database/{database.name}", auth=("root", ARANGO_PASSWORD), timeout=60,
        )
        if answer.status_code != httpx.codes.NOT_FOUND:  # it was never made
            answer.raise_for_status()


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(logger, monkeypatch)
        else:
            database = request.getfixturevalue("arango_database")
            database.created = True  # connecting makes it, also when the schema after that fails
            provider = await connect_arango(logger, database.name)
    except Exception as e:
        backend_unavailable(request.param, e)
    yield provider
    await provider.disconnect()


@pytest.fixture
def org_id() -> str:
    return uuid.uuid4().hex[:24]


@pytest.fixture
def write_conflict(graph: object) -> Callable[[], Exception]:
    if isinstance(graph, ArangoHTTPProvider):
        return lambda: ArangoQueryError("AQL", 409, '{"errorNum": 1200, "errorMessage": "write-write conflict"}')
    return lambda: TransientError("Neo.TransientError.Transaction.DeadlockDetected: deadlock detected")
