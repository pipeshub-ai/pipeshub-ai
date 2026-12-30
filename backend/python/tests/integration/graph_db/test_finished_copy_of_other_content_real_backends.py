"""Run ``finished_copy_of_other_content_contract`` on Neo4j and ArangoDB, with a real Qdrant."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.finished_copy_of_other_content_contract import (  # noqa: F401
    test_a_content_update_does_not_take_the_files_own_earlier_copy_back,
    test_a_copy_stored_for_a_reader_is_not_shared,
    test_a_copy_that_names_no_checksum_is_not_shared_with_another_file,
    test_a_file_indexed_while_the_first_one_is_rebuilt_keeps_its_own_copy,
    test_a_file_never_gets_a_finished_files_copy_of_other_content,
    test_a_file_replaced_by_a_pdf_over_the_page_limit_does_not_keep_its_earlier_text,
    test_a_file_replaced_without_a_checksum_is_not_finished_on_its_earlier_text,
    test_a_file_saved_right_before_a_rebuild_is_given_up_is_indexed_by_its_own_run,
    test_a_file_still_shares_a_finished_files_copy_of_its_content,
    test_a_file_that_already_names_the_other_files_copy_leaves_it,
    test_a_file_that_cannot_be_downloaded_says_nothing_about_the_files_that_wait,
    test_a_file_that_waits_for_a_run_on_earlier_content_is_indexed_itself,
    test_a_force_reindex_replaces_a_stored_copy_of_other_content,
    test_a_group_of_files_on_an_old_copy_costs_one_run_together,
    test_a_lost_copy_is_written_in_place_only_when_all_its_files_have_this_content,
    test_a_page_is_not_finished_on_a_copy_that_another_page_shares_with_other_content,
    test_a_page_saved_by_a_sync_alone_waits_for_its_update,
    test_a_rebuild_does_not_finish_a_file_on_its_earlier_copy,
    test_a_rebuild_does_not_finish_a_file_that_is_saved_while_its_points_are_written,
    test_a_rebuild_finishes_a_file_that_has_no_checksum,
    test_a_rebuild_finishes_a_file_that_is_marked_queued_while_its_message_is_handled,
    test_a_rebuild_leaves_the_checksum_that_the_next_sync_compares_with,
    test_a_rebuild_run_ends_with_an_error_when_the_broker_refuses_the_files_own_run,
    test_a_rebuild_that_never_finds_what_it_compared_ends_with_a_reason,
    test_a_reset_file_with_new_content_leaves_the_shared_copy_in_either_order,
    test_a_run_does_not_write_over_a_copy_that_a_file_is_attaching_to,
    test_a_run_does_not_write_over_a_copy_that_another_file_took_while_it_was_parsed,
    test_an_unchanged_pdf_over_the_page_limit_keeps_its_text,
    test_each_rebuild_sends_a_file_that_still_fails_once,
    test_equal_pages_cost_what_they_did,
    test_nothing_is_finished_on_the_earlier_text_while_the_stored_copy_cannot_be_read,
    test_the_first_files_later_update_takes_the_second_files_copy,
    test_the_other_files_move_to_a_new_copy_only_when_it_is_of_their_content,
    test_the_points_stay_when_the_other_files_cannot_be_read,
    test_the_store_hands_over_only_the_content_that_was_asked_about,
    test_the_sweep_sends_the_waiting_files_when_the_next_one_no_longer_waits_with_them,
    test_the_waiting_files_are_not_lost_when_the_finished_files_copy_cannot_be_read,
    test_the_waiting_files_are_not_lost_when_the_next_one_cannot_be_sent,
    test_the_waiting_files_get_the_result_after_the_hand_over_found_the_id_busy,
    test_the_waiting_files_go_on_when_the_process_ends_before_the_next_one_is_sent,
    test_unchanged_files_back_from_the_trash_cost_one_run_each,
    test_what_a_rebuild_costs_for_files_that_share_a_copy,
    test_without_the_sweep_every_waiting_file_is_sent,
    two_readers,
)
from tests.integration.graph_db.waiting_file_keeps_its_index_contract import (
    World,
    make_world,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[World]:
    async for w in make_world(request.param, monkeypatch, str(tmp_path)):
        yield w
