"""Run ``waiting_file_keeps_its_index_contract`` on Neo4j and ArangoDB, with a real Qdrant."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.waiting_file_after_an_empty_result_contract import (  # noqa: F401
    test_a_file_of_another_collection_does_not_take_an_emptied_files_id,
    test_a_file_saved_with_the_content_of_an_emptied_file_keeps_its_own_id,
    test_a_rebuild_leaves_an_empty_file_out_whatever_id_it_holds,
    test_a_waiting_file_released_with_an_empty_result_keeps_its_own_id,
)
from tests.integration.graph_db.waiting_file_after_failure_contract import (  # noqa: F401
    test_a_failure_settled_without_raising_keeps_the_waiting_files_id,
    test_a_file_saved_with_other_bytes_is_sent_again_by_the_sweep_when_its_event_is_lost,
    test_a_rebuild_after_the_failure_reads_the_waiting_files_own_copy,
    test_a_waiting_file_of_another_organisation_is_not_touched,
    test_a_write_in_between_never_leaves_the_first_files_id,
    test_only_a_finished_result_hands_over_the_id_and_the_copies_are_named,
)
from tests.integration.graph_db.waiting_file_beside_a_kept_copy_contract import (  # noqa: F401
    test_a_failure_beside_a_kept_copy_leaves_the_waiting_files_id,
    test_a_finished_result_beside_a_kept_copy_hands_over_the_new_id,
    test_an_empty_result_beside_a_kept_copy_leaves_the_waiting_files_id,
)
from tests.integration.graph_db.waiting_file_keeps_its_index_contract import (  # noqa: F401
    World,
    make_world,
    test_a_failure_of_a_file_never_indexed_leaves_the_waiting_files_id,
    test_a_waiting_file_keeps_its_own_content_when_the_file_it_waited_for_fails,
    test_the_reads_tell_the_two_files_apart,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[World]:
    async for w in make_world(request.param, monkeypatch, str(tmp_path)):
        yield w
