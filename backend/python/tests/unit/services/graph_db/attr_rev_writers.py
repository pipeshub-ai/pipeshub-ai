"""Every provider method that writes, by how a write of a record or its type row is proven to bump the record's ``attrRev``
and ``changedAt``. The methods are those ``tests/unit/connectors/graph_provider_classes.py`` does not class
as READS: a method added to the interface fails ``test_attr_rev_writer_classification.py`` until it is put in one bucket here.

- ``NODE_WRITERS``: generic node writers that take a node ``collection`` and write its properties. Run on a real store, on
  ``records`` and on a type collection (``tickets``): both bump the record (``test_claim_writes_real_backends.py``).
- ``RECORD_WRITERS``: write a record by purpose. Run on a real store on a record, which is bumped.
- ``STORE_BUMPED``: may write a record's properties, with no recipe here. ArangoDB's computed values and PostgreSQL's
  trigger (graph_0046) bump every write of a record in the store; Neo4j has no such hook, so
  ``test_every_neo4j_record_write_bumps_it`` checks each of its statements that writes a Record.
- ``NOT_A_NODE_PROPERTY_WRITE``: take a ``collection`` but write no node properties (edges, deletes) or no record or type
  row (sync points, taxonomy, apps). ``lock_nodes`` changes no value either, but its write still bumps a record: one extra
  look for the feed. Never use it in the writer of resolved values, which would loop.
- ``NO_RECORD_WRITE``: write no record and no type row. ``lock_records`` changes no value of a record, but on ArangoDB and
  PostgreSQL its write bumps the record, as with ``lock_nodes``.
- ``DOES_NOT_BUMP``: write a record's resolved values, an output of the record index: they must NOT bump, or the feed hands the
  record back and the projection loops. Each has a real-store recipe that proves ``attrRev`` and ``changedAt`` unchanged
  (``tests/integration/graph_db/test_projection_feed_real_backends.py``), and the Neo4j scan allowlists its statement.
"""

from __future__ import annotations

NODE_WRITERS = frozenset("""
    batch_update_nodes batch_upsert_nodes compare_and_set_nodes create_node_if_absent ensure_nodes increment_node_field
    update_node update_node_fields_if update_node_fields_if_match update_node_if_match update_node_if_unchanged
    update_nodes_fields_if_match update_nodes_if
""".split())

RECORD_WRITERS = frozenset("""
    batch_upsert_records set_record_properties update_record_fields_for_ids update_indexing_status_for_record_ids
    compare_and_set_indexing_status reset_indexing_status_for_connector soft_delete_records
""".split())

STORE_BUMPED = frozenset("""
    backfill_code_path_scope backfill_hierarchy backfill_indexed_copy_flags backfill_trash_timestamps
    batch_upsert_record_permissions claim_push_record compare_and_set_record_fields
    mark_orphan_named_entities clear_orphan_named_entity_marks clear_named_entity_persist_retry
    schedule_named_entity_persist_retry schedule_named_entity_reextract schedule_named_entity_reproject
    delete_record delete_record_by_external_id delete_records_and_relations delete_records_recursive delete_single_record
    link_record_to_group migrate_legacy_kb_to_app normalize_folder_mime_types purge_trashed_records record_purge_failure
    records_accept_indexed_copy reindex_record_group_records reindex_single_record remove_orphan_owed_markers reset_stuck_purges
    restore_records retag_push_record set_owed_due_time settle_owed_copy stamp_kh_listing_state transition_unsupported
    update_queued_duplicates_status upsert_record_under_parent write_attempt_start execute_query
    unlink_nodes_missed_by_full_sync copy_document_relationships page_records_for_vector_membership_backfill
    stage_state_followers_cas
    attach_link_keys finish_key_probe replace_record_refs
""".split())

NOT_A_NODE_PROPERTY_WRITE = frozenset("""
    add_taxonomy_aliases batch_create_edges batch_delete_edges batch_update_connector_status create_edges_if_absent
    create_taxonomy_node_if_absent delete_all_edges_for_node delete_edge delete_edges_between_collections
    delete_edges_by_relationship_types delete_edges_by_source_keys delete_edges_from delete_edges_of_nodes delete_edges_to
    delete_edges_to_groups delete_edges_touching_nodes delete_node_if_match delete_nodes delete_nodes_and_edges delete_nodes_if
    delete_orphan_nodes delete_record_entity_relations ensure_app_membership ensure_taxonomy_hierarchy_edge lock_nodes
    migrate_legacy_relation_edge move_taxonomy_edges remove_nodes_by_field remove_sync_point replace_edges_to
    replace_record_entity_relations replace_records_entity_relations update_edge update_sync_point_if upsert_authenticated_as
    upsert_sync_point
    create_sync_point_if_absent
""".split())

NO_RECORD_WRITE = frozenset("""
    materialise_links set_link_eligibility
    add_named_entity_aliases add_user_to_all_team apply_verified_user_email backfill_app_org_ids backfill_block_name_folded close_push_doors
    backfill_chat_authors backfill_role_carriers batch_create_entity_relations batch_create_user_app_edges batch_update_team_member_roles
    batch_upsert_app_roles batch_upsert_app_users batch_upsert_node_relations batch_upsert_orgs batch_upsert_people
    user_email_unit batch_upsert_record_groups batch_upsert_user_groups begin_transaction bulk_get_entity_ids_by_email clone_agent_template
    commit_transaction connect copy_named_entity_mentions create_inherit_permissions_relation_record_group
    create_kb_permissions create_named_entities_if_absent create_organization_if_absent create_record_group_relation
    create_record_groups_relation create_record_relation delete_agent delete_agent_template delete_all_team_permissions
    delete_blocks_for_records delete_connector_instance delete_connector_sync_edges delete_dangling_edges
    delete_orphan_blocks
    delete_access_edges_of_missing_records
    delete_dangling_named_entity_mentions delete_dangling_named_entity_values delete_inherit_permissions_relation_record_group
    delete_kb_hub_app delete_org_data_page delete_orphan_named_entities delete_parent_child_edge_to_record
    delete_sync_points_by_connector_id delete_team_member_edges delete_unlinked_taxonomy_nodes disconnect
    drop_record_group_walk_index drop_redundant_group_edges ensure_all_team_with_users ensure_pipeline_schema
    ensure_record_change_index ensure_record_group_walk_index ensure_schema ensure_team_app_edge explain_graph
    external_memberships_kept
    kb_exists kh_scope_enabled kh_scope_forget kh_scope_mark_changed kh_scope_mark_stale kh_scope_reset_syncing
    kh_scope_restamp_stale kh_scope_stamp kh_scope_sync_ended lock_external_app_memberships lock_grant_apps lock_records
    log_scope_deletion migrate_agent_hub_knowledge migrate_person_to_user name_knowledge_hub_parents organization_exists
    page_entity_index_source permission_hierarchy_view permission_stamp_graph purge_deletion_log purge_trash_kept_record_groups
    reap_stale_external_app_relations relink_classified_departments remove_authenticated_as remove_dangling_team_edges
    remove_grants_on_records_owned_by remove_kb_permission limit_project_files_access remove_listed_authenticator_links
    remove_user_access_to_connector remove_user_access_to_record
    replace_named_entity_values replace_record_permissions restore_external_memberships rollback_transaction
    set_connector_declaration set_directory_link set_project_files_team_level split_link_edges stage_state_compare_and_set stage_state_create stage_state_get
    stage_states_delete_for_virtual_records stage_states_delete_unheld_revisions stage_states_for_revision stage_states_stale
    stage_states_unheld_revisions stamp_external_org_parents stamp_kh_children_order stash_external_memberships
    store_page_token store_time sweep_deleted_connector_writes take_back_kept_record_group trim_deletion_log update_agent
    update_agent_template update_drive_sync_state update_kb_permission update_knowledge_base update_user_sync_state
    upsert_person_by_email upsert_person_by_source_key mark_people_merged move_merged_person_relations delete_merged_person
""".split())

DOES_NOT_BUMP = frozenset("""
    write_resolved_values
""".split())

BUCKETS = {
    "NODE_WRITERS": NODE_WRITERS, "RECORD_WRITERS": RECORD_WRITERS, "STORE_BUMPED": STORE_BUMPED,
    "NOT_A_NODE_PROPERTY_WRITE": NOT_A_NODE_PROPERTY_WRITE, "NO_RECORD_WRITE": NO_RECORD_WRITE,
    "DOES_NOT_BUMP": DOES_NOT_BUMP,
}
