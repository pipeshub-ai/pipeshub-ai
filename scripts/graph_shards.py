"""Split the real-graph tests that backend-matrix.yml runs on each graph store into shards.

One job per store ran every real-graph test; on Neo4j that reached 37-43 min of a 45-min limit, so pull requests touching
graph code were cancelled. Each store now runs the same tests in SHARD_COUNT jobs (`graph · neo4j (k/n)`).

Which files run is unchanged: `discovered()` is the discovery the job always ran (see the workflow header). Every
discovered file runs in exactly one shard. Shards 1 to n-1 run the discovered files under the paths NAMED gives them; the
last shard runs every discovered file they do not name, so a new real-graph test runs without editing this file.
scripts/test_graph_shards.py checks that every named path is still discovered, no path is named twice, and the workflow
runs every shard on both stores.

Run (from anywhere): python3 scripts/graph_shards.py <k>/<n> prints shard k's test files, relative to backend/python.

To rebalance, move paths between shards so each shard job's time is about even. The minutes next to each path are
Neo4j / ArangoDB test time of the run named at the top of NAMED; a shard job adds about 8 min of set-up (see the rule there).
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

from integration_discovery import SIMULATOR_URL, discover

PYTHON_ROOT = Path(__file__).resolve().parent.parent / "backend" / "python"

SHARD_COUNT = 7

# What makes a file a real-graph test: the integration suites' endpoints, the harness suites' (tests/support/it_backends.py)
# and a connection through tests/integration/real_graph.py. backend/python/tests/cohesion/test_backend_matrix_graph_discovery.py
# holds that every suite reading a graph endpoint is found by it, and tests/integration/store_lane.py runs the same set locally.
GRAPH_NEEDS = r"NEO4J_IT_URI|ARANGO_IT_URL|NEO4J_TEST_URI|ARANGO_TEST_URL|tests\.integration\.real_graph"
# SIMULATOR_URL: a suite against a simulator (the connectors or Slack one, or any later), which no graph job serves; it could
# only skip there.
GRAPH_NOT = "ARTIFACTS_IT_STORAGE_URL|NEO4J_IT_PRESET|" + SIMULATOR_URL
# graph_permissions reads KH_PERM_* stores and wipes them: permission-conformance.yml and graph-org-isolation.yml run it, and in a
# graph job its cases could only skip. graph_to_pg: the copy into PostgreSQL needs both stores and switches ArangoDB to read-only mode; graph-migrate.yml runs it.
GRAPH_EXCLUDED_DIRS = ("tests/integration/gitlab_simulated", "tests/integration/graph_db/postgres", "tests/integration/kh_browse_cost",
                       "tests/integration/graph_to_pg", "tests/integration/graph_permissions")

# Test time per shard in run 48955238205 (Neo4j / ArangoDB, minutes): 19 / 18, 31 / 12, 24 / 13, 15 / 21. The 31 was test_unplaced[3] at 886 s: the statement behind it planned a walk
# down from the App and expanded 154 million edges (`_kh_v3_row_from_app`, fixed by #7904); with that fix shard 2 is about 17 min, and the oracle file can then move there.
# A job adds about 8 min of set-up to its tests and is cancelled at 45 min, so keep a shard's tests below about 30 min on the slowest runner.
NAMED: dict[int, tuple[str, ...]] = {
    1: (
        "tests/integration/github_teams",  # 7.8 / 7.8
        "tests/integration/graph_db/test_jira_dc_issue_security_real_backends.py",  # 0.8 / 0.3
        # Moved out of the last shard with the author-filter files below (Neo4j seconds in run 148867016976, 2026-12-10).
        "tests/integration/graph_db/test_kh_parent_node_real_backends.py",  # 11 / 12 s
        "tests/integration/test_connector_resume_requeue_e2e.py",  # 2 / 1 s
        "tests/integration/graph_db/test_access_live_group_real_backends.py",  # 94 / 55 s
        "tests/integration/graph_db/test_code_path_scope_real_backends.py",  # 68 / - s
        "tests/integration/graph_db/test_knowledge_publications.py",  # 2 / 1 s
        "tests/integration/graph_db/test_inactive_sweep_cost_real_backends.py",  # 4 / 2 s
    ),
    2: (
        "tests/integration/graph_db/test_partial_write_failures_real_backends.py",  # 5.2 / 0.3
        "tests/integration/test_tool_bounds_unplaced_members_neo4j_e2e.py",  # 886 s in run 48955238205 (the walk down from the App, see above); about 50 s after
        "tests/integration/graph_db/test_graph_view_paging_real_backends.py",  # 1.3 / 1.1
        "tests/integration/graph_db/test_kb_delete_real_backends.py",  # 0.6 / 0.9
        # The author-filter suites #7203 added (4d325ebe0d); in the last shard, which takes every file not named, they took it past the 45-min limit.
        "tests/integration/graph_db/test_people_candidates_real_backends.py",  # 2 / 2 s
        "tests/integration/graph_db/test_records_matching_real_backends.py",  # 3 / 3 s
        "tests/integration/graph_db/test_kh_author_filter_real_backends.py",  # 92 / 27 s
        # Moved out of the last shard (Neo4j / ArangoDB seconds of each file in run 48950648844, a file's time being from the last progress line of the file before it to its own last).
        "tests/integration/graph_db/test_restricted_page_search_real_backends.py",  # 115 / 151 s
        "tests/integration/graph_db/test_kh_browse_arrow_property_real_backends.py",  # 19 / 40 s
        "tests/integration/test_connector_delete_vector_cleanup_e2e.py",  # 3 / 2 s
        "tests/integration/graph_db/test_record_diagnostics_provider_real_backends.py",  # 1 / 1 s
        "tests/integration/graph_db/test_agent_engine_profile.py",  # 4 / 1 s
        "tests/integration/graph_db/test_knowledge_hub_file_size_fallback.py",  # 16 / 2 s
        "tests/integration/graph_db/test_hidden_collection_grep_scope_real_backends.py",  # 0 / 1 s
        "tests/integration/graph_db/test_project_access_end_real_backends.py",  # new, not measured
        # Balanced from run 48950648844: shard 4 ran 26 min on Neo4j and 33 min on ArangoDB of tests, shards 2 and 3 7 to 16.
        "tests/integration/graph_db/test_agent_people_real_backends.py",  # 90 / 108 s
        "tests/integration/graph_db/test_arango_edge_race_processes.py",  # - / 134 s
        "tests/integration/graph_db/test_kh_split_numbered_pages_real_neo4j.py",  # 92 / - s
        "tests/integration/graph_db/test_record_filter_review_real_backends.py",  # 68 / 168 s
        "tests/integration/test_demo_people_graph_e2e.py",  # 82 / 199 s
    ),
    3: (
        "tests/integration/test_tool_bounds_neo4j_e2e.py",  # 5.1 / 0
        "tests/integration/graph_db/test_linear_access_real_backends.py",  # 1.3 / 1.0
        "tests/integration/test_knowledge_hub_app_browse_e2e.py",  # 0.9 / 0
        "tests/integration/graph_db/test_kh_browse_denied_children_real_backends.py",  # 0.7 / 0.2
        "tests/integration/graph_db/test_kh_declared_group_cross_connector_real_backends.py",  # 0.7 / 0.1
        "tests/integration/graph_db/test_jira_issue_security_real_backends.py",  # 0.6 / 0.4
        "tests/integration/graph_db/test_permitted_entity_records_differential.py",  # 0.1 / 1.9
        "tests/integration/graph_db/test_people_lookup_real_backends.py",  # 78 / 68 s
        "tests/integration/graph_db/test_record_filter_driver_real_backends.py",  # 296 / 140 s
        "tests/integration/graph_db/test_record_filter_hot_unreadable_real_backends.py",  # 42 / 51 s
        "tests/integration/graph_db/test_people_filter_real_backends.py",  # 34 / 12 s
        # Balanced from run 48950648844 (see shard 2).
        "tests/integration/graph_db/test_knowledge_read_matrix.py",  # 50 / 140 s
        "tests/integration/graph_db/test_waiting_record_pages_real_backends.py",  # 30 / 66 s
        "tests/integration/graph_db/test_record_filter_oracle_real_backends.py",  # 234 / 47 s in run 48955238205; stays here until #7904 is on main (shard 2 ran 31 min there, 886 s of it test_unplaced[3])
        # Moved out of the last shard, which took 33 to over 45 min on Neo4j and 30 to 37 min on ArangoDB while this one took 12 to 19 (seconds in run 52085109725).
        "tests/integration/graph_db/test_kh_connector_page_cursor_large_neo4j.py",  # 215 / - s, 11 s in another run
        "tests/integration/graph_db/test_merge_people_real_backends.py",  # 107 / 7 s
        "tests/integration/graph_db/test_reindex_after_sync_real_backends.py",  # 102 / 83 s
        "tests/integration/graph_db/test_record_rows_hidden_volume_real_backends.py",  # 75 / 135 s
        "tests/integration/graph_db/test_record_diagnostics_schema_arango.py",  # - / 102 s
    ),
    # The files of 20 s and more that the last shard held: with the custom source suites it was cancelled at 45 min on both stores, after 82 % of its cases on Neo4j
    # and 54 % on ArangoDB. Spread by each file's slowest time in runs 52233120941 and 52215006710 (Neo4j / ArangoDB seconds; a file not measured counted as 30), so that every
    # shard has at most about 25 min of tests there. What is not named, the small files and any new one, runs in the last shard.
    4: (
        "tests/integration/graph_db/test_artifact_source_access_real_backends.py",  # 26 / 13
        "tests/integration/graph_db/test_code_graph_real_backends.py",  # 26 / 10
        "tests/integration/graph_db/test_connector_enumeration_memory.py",  # not measured
        "tests/integration/graph_db/test_custom_source_derived_data.py",  # 36 / 18
        "tests/integration/graph_db/test_custom_source_graph_writes.py",  # 30 / 15
        "tests/integration/graph_db/test_custom_source_lost_event.py",  # 7 / 4
        "tests/integration/graph_db/test_custom_source_writer_replaced_content.py",  # 12 / 22
        "tests/integration/graph_db/test_deletion_log_real_backends.py",  # 21 / 6
        "tests/integration/graph_db/test_finished_copy_of_other_content_real_backends.py",  # 490 / 780
        "tests/integration/graph_db/test_named_entity_graph_contract.py",  # 20 / 14
        "tests/integration/graph_db/test_neo4j_client_cyclic_garbage.py",  # 28 / -
        "tests/integration/graph_db/test_permitted_entity_records_real_backends.py",  # 35 / 6
        "tests/integration/graph_db/test_push_door_arango_schema.py",  # not measured
        "tests/integration/graph_db/test_record_access_batch.py",  # 21 / 3
        "tests/integration/graph_db/test_record_listing_keyset_real_backends.py",  # 23 / 30
        "tests/integration/graph_db/test_record_write_timeout_retry_real_neo4j.py",  # 27 / -
        "tests/integration/graph_db/test_search_under_filters_e2e_real_backends.py",  # 38 / 5
        "tests/integration/graph_db/test_unindexed_people_real_backends.py",  # 30 / 7
        "tests/integration/pg_fault/test_fault_recovery.py",  # not measured
        "tests/integration/test_soft_delete_mail_attachments_e2e.py",  # 29 / 10
    ),
    5: (
        "tests/integration/graph_db/test_arango_record_locks_at_commit_real_backend.py",  # - / 117
        "tests/integration/graph_db/test_backend_env.py",  # not measured
        "tests/integration/graph_db/test_code_graph_bounded_build_real_backends.py",  # 43 / 38
        "tests/integration/graph_db/test_connector_off_twin_real_backends.py",  # 63 / 39
        "tests/integration/graph_db/test_connector_walk_plans_real_neo4j.py",  # 272 / -
        "tests/integration/graph_db/test_custom_source_doors.py",  # 77 / 86
        "tests/integration/graph_db/test_custom_source_not_offered.py",  # not measured
        "tests/integration/graph_db/test_custom_source_old_text.py",  # 54 / 95
        "tests/integration/graph_db/test_custom_source_told_after_commit.py",  # 11 / 23
        "tests/integration/graph_db/test_deleted_among_worlds_real_backends.py",  # 3 / 21
        "tests/integration/graph_db/test_drupal_wiki_access_real_backends.py",  # 28 / 14
        "tests/integration/graph_db/test_full_sync_unlink_real_backends.py",  # 44 / 18
        "tests/integration/graph_db/test_index_diet_neo4j.py",  # 74 / -
        "tests/integration/graph_db/test_ingest_rows_arango.py",  # - / 82
        "tests/integration/graph_db/test_jira_restricted_comments_real_backends.py",  # 18 / 30
        "tests/integration/graph_db/test_kb_push_real_backends.py",  # 15 / 60
        "tests/integration/graph_db/test_record_diagnostics_conformance.py",  # 36 / 11
        "tests/integration/graph_db/test_record_diagnostics_rewiden_arango.py",  # - / 99
        "tests/integration/graph_db/test_record_diagnostics_steady_load_arango.py",  # - / 54
        "tests/integration/graph_db/test_record_rows_access_paths_real_backends.py",  # 22 / 7
        "tests/integration/graph_db/test_skill_candidate_org_scope_real_backends.py",  # 1 / 23
        "tests/integration/graph_db/test_waiting_file_keeps_its_index_real_backends.py",  # not measured
        "tests/integration/test_parent_lookup_index_e2e.py",  # not measured
        "tests/integration/test_soft_delete_checklist_e2e.py",  # 64 / 29
        "tests/integration/test_trash_purge_e2e.py",  # 67 / 54
    ),
    6: (
        "tests/integration/graph_db/test_access_check_plan_neo4j_real_backends.py",  # 63 / -
        "tests/integration/graph_db/test_arango_custom_source_problems.py",  # - / 31
        "tests/integration/graph_db/test_changed_file_own_copy_real_backends.py",  # 116 / 139
        "tests/integration/graph_db/test_cleanup_contract_real_backends.py",  # 75 / 30
        "tests/integration/graph_db/test_confluence_cloud_recreated_account_real_backends.py",  # not measured
        "tests/integration/graph_db/test_custom_source_full_sync.py",
        "tests/integration/graph_db/test_custom_source_full_sync_writers.py",  # not measured
        "tests/integration/graph_db/test_custom_source_locks.py",  # 30 / 21
        "tests/integration/graph_db/test_custom_source_person_changes.py",  # not measured
        "tests/integration/graph_db/test_custom_source_writer.py",  # 83 / 124
        "tests/integration/graph_db/test_duplicate_promotion_before_enrichment_real_backends.py",  # 26 / 26
        "tests/integration/graph_db/test_fresh_org_first_call_real_backends.py",  # 52 / 62
        "tests/integration/graph_db/test_grant_writers_generated_real_backends.py",  # 31 / 38
        "tests/integration/graph_db/test_grant_writers_one_connector_real_backends.py",  # 67 / 83
        "tests/integration/graph_db/test_hard_delete_agent_real_backends.py",  # 7 / 27
        "tests/integration/graph_db/test_jira_dc_restricted_comments_real_backends.py",  # 54 / 23
        "tests/integration/graph_db/test_kb_push_images_real_backends.py",  # 22 / 39
        "tests/integration/graph_db/test_licence_gate_write_real_backends.py",  # 72 / 62
        "tests/integration/graph_db/test_link_order_real_backends.py",  # 30 / 26
        "tests/integration/graph_db/test_record_diagnostics_schema_lock_arango.py",  # - / 41
        "tests/integration/graph_db/test_record_query_real_backends.py",  # 64 / 35
        "tests/integration/graph_db/test_source_version_time_real_backends.py",  # 21 / 8
        "tests/integration/pg_fault/test_connection_loss.py",  # not measured
        "tests/integration/test_dropped_copies_never_served_e2e.py",  # 87 / 71
        "tests/integration/test_record_visibility_e2e.py",  # 28 / 24
    ),
}


def discovered() -> list[str]:
    """Every real-graph test file, relative to backend/python.

    A file needs a graph store when it, a module it imports or a conftest above it names one. Files that also need
    storage run in the storage job; files that need a server started at a memory preset (NEO4J_IT_PRESET), or the
    a simulator (``SIMULATOR_URL``: CONNSIM_URL, SLACK_SIM_URL, ...), are run by hand against one; the GitLab simulator, the PostgreSQL provider and
    the Knowledge Hub browse cost budgets (permission-conformance.yml, kh-browse-cost) have jobs of their own.
    """
    with contextlib.chdir(PYTHON_ROOT):  # discovery names modules after paths relative to the import root
        return discover(
            Path("tests/integration"), GRAPH_NEEDS, GRAPH_NOT, exclude_dirs=[Path(d) for d in GRAPH_EXCLUDED_DIRS]
        )


def under(path: str, named: str) -> bool:
    return path == named or path.startswith(named + "/")


def shard_files(shard: int, files: list[str]) -> list[str]:
    """The files of `files` that `shard` runs."""
    if shard == SHARD_COUNT:
        return [f for f in files if not any(under(f, p) for paths in NAMED.values() for p in paths)]
    return [f for f in files if any(under(f, p) for p in NAMED[shard])]


def main(argv: list[str]) -> int:
    shard, _, count = (argv[0] if len(argv) == 1 else "").partition("/")
    if not (shard.isdigit() and count == str(SHARD_COUNT) and 1 <= int(shard) <= SHARD_COUNT):
        sys.stderr.write(f"usage: graph_shards.py <k>/{SHARD_COUNT}, 1 <= k <= {SHARD_COUNT}\n")
        return 2
    files = shard_files(int(shard), discovered())
    if not files:
        # pytest given no paths would run every test it finds, not none
        sys.stderr.write(f"shard {argv[0]} has no test files\n")
        return 1
    sys.stdout.write("\n".join(files) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
