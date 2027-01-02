"""What every record-reading method of ``IGraphDBProvider`` returns for a record in the trash.

A record is in the trash while ``isDeleted`` is true. Each method is in exactly
one class:

``PARAM``  takes ``visibility: RecordVisibility`` (default ``LIVE``).
``LIVE``   always leaves trashed records out; no caller may see them.
``ALL``    returns trashed records too, on purpose; the reason says why.
``WRITE``  changes records rather than reading them.

``tests/unit/services/graph_db/test_record_visibility_registry.py`` fails when a
record method on the interface is missing here (the batch access check and the
knowledge hub listing are not named for records, and are listed all the same), and
``tests/integration/test_record_visibility_e2e.py`` checks the classes against a
real Neo4j and a real ArangoDB. Adding a method to the interface means adding it
here, which means deciding what it does with the trash.
"""

from __future__ import annotations

from enum import Enum


class Rule(str, Enum):
    PARAM = "PARAM"
    LIVE = "LIVE"
    ALL = "ALL"
    WRITE = "WRITE"


_SYNC_LOOKUP = (
    "connector sync lookup: None makes the caller create the record, so hiding "
    "a trashed one would mint a duplicate"
)
_BY_KEY = "point read by key; the caller already holds the id and decides"
_STRUCTURE = "graph structure around a record the caller already resolved"
_FK_NEIGHBOURS = (
    _STRUCTURE + "; callers that name the neighbours (chat, fetch_full_record) keep only "
    "those get_records_by_record_ids returns LIVE"
)

REGISTRY: dict[str, tuple[Rule, str]] = {
    # Visibility chosen by the caller.
    "get_record_by_external_id": (Rule.PARAM, "connector sync passes ALL through GraphDataStore"),
    "get_records_by_connector_external_ids": (
        Rule.PARAM, "get_record_by_external_id for a batch: GraphDataStore passes ALL for work periods",
    ),
    "get_records_by_status": (Rule.PARAM, "reindex, rebuild and sync sweeps must skip the trash"),
    "get_records_by_parent": (Rule.PARAM, "a folder whose children are all trashed reads as empty"),
    "get_records_by_record_ids": (Rule.PARAM, "search hydrates only live records"),
    "get_records_by_virtual_record_id": (
        Rule.PARAM,
        "LIVE decides whether a VRID's vectors may be deleted; the orphan sweeper asks DELETED",
    ),
    "get_virtual_record_ids_in_use": (
        Rule.PARAM,
        "get_records_by_virtual_record_id for a page of VRIDs: the orphan sweeper asks LIVE, then DELETED",
    ),
    "get_record_by_external_revision_id": (
        Rule.PARAM,
        "rename detection asks LIVE: after a hard delete there is no old record, so the item is new",
    ),
    # Gates: a trashed record must never pass.
    "check_access": (
        Rule.LIVE, "the batch access check behind every open, listing and search hit: trashed means no access",
    ),
    "check_record_access_with_details": (Rule.LIVE, "the access check: trashed means no access"),
    "get_organization_record_reach": (Rule.LIVE, "a trashed record does not make an extracted organisation searchable"),
    "get_accessible_virtual_record_ids": (Rule.LIVE, "the search permission map"),
    "get_accessible_virtual_record_copies": (Rule.LIVE, "the search permission map, every copy kept"),
    "filter_accessible_virtual_record_ids": (Rule.LIVE, "search permission check"),
    "filter_accessible_record_ids": (Rule.LIVE, "search permission check"),
    "get_stage_states_with_records": (
        Rule.LIVE, "picks records to re-run a stage on; a trashed record is not re-run",
    ),
    "get_record_content_revs": (
        Rule.LIVE, "re-checks a stage retry's selection; a record trashed since is not re-run",
    ),
    "find_duplicate_records": (Rule.LIVE, "a copy must not take COMPLETED from a record without vectors"),
    "find_next_queued_duplicate": (Rule.LIVE, "dedup never hands work to a trashed record"),
    "update_queued_duplicates_status": (Rule.LIVE, "dedup never copies status onto a trashed record"),
    "get_failed_records_by_org": (Rule.LIVE, "retrying a trashed record would re-index it"),
    "get_slack_message_records_in_span": (
        Rule.LIVE, "the Slack reconcile deletes what it returns; a trashed record is already gone",
    ),
    "get_records_by_record_group": (Rule.LIVE, "reindex keyset walk"),
    "chat_records_unmarked": (
        Rule.ALL, "a trashed chat record with no mark holds the stamp back until it is purged, which keeps the line: the safe side",
    ),
    "get_records_by_parent_record": (Rule.LIVE, "reindex keyset walk"),
    "sample_record_ids_in_group": (Rule.LIVE, "access sample of a code repository"),
    "get_records_owned_by": (Rule.LIVE, "a returning owner's records read again as it: one in the trash stays closed until it comes back"),
    "get_record_by_weburl": (Rule.LIVE, "resolves links and agent references"),
    "get_records_by_weburls": (Rule.LIVE, "joins a record to the records at the addresses it pastes"),
    "get_address_links_batch": (Rule.LIVE, "shown to the model as what mentions a record and what it mentions"),
    "get_issue_sites": (Rule.LIVE, "reads the Jira sites of live tickets to resolve issue keys in text"),
    "get_records_linking_to_weburls": (Rule.LIVE, "joins a newly indexed record to the records that pasted its address"),
    "get_linked_records": (Rule.LIVE, "shown to users"),
    "get_entity_candidate_records": (Rule.LIVE, "knowledge-graph entity tools list these records to users"),
    "page_record_ids_by_type": (Rule.LIVE, "the record-people backfill links live records only"),
    "get_permitted_entity_records": (Rule.LIVE, "knowledge-graph entity tools list these records to users"),
    "get_record_ids_matching": (Rule.LIVE, "callers list these records to users"),
    "record_filter_page": (Rule.LIVE, "a filtered search's candidates; the access check then decides what is shown"),
    "get_record_query_candidates": (Rule.LIVE, "record queries count and list these records to users"),
    "get_recent_record_keys": (Rule.LIVE, "the empty-name people list reads the authors of these records, after the access check"),
    "get_record_query_rows": (Rule.LIVE, "record queries show these rows to users"),
    "count_record_query_rows": (Rule.LIVE, "dashboards show users how many there are"),
    "get_records_for_named_entities": (Rule.LIVE, "entity filters and find_records_by_value list these records to users"),
    "filter_nodes_with_permission_role": (
        Rule.LIVE, "the Location trail's ancestor check: the access check admits no trashed folder",
    ),
    "get_records_pending_duplicate_reconcile": (
        Rule.LIVE, "the reconcile sweep copies taxonomy onto duplicates; a trashed record gets none",
    ),
    # Browse surfaces, already filtered.
    "get_kb_children": (Rule.LIVE, "KB browse"),
    "get_folder_children": (Rule.LIVE, "folder browse"),
    "get_knowledge_hub_connector_page_v3": (
        Rule.LIVE, "Knowledge Hub browse and search, which is the All Records list too",
    ),
    "get_connector_stats": (Rule.LIVE, "counts"),
    # Returned whatever their state.
    "get_record_by_id": (Rule.ALL, _BY_KEY + "; content access is gated by TieredRecordAuthorizer"),
    "get_typed_records_batch": (Rule.ALL, _BY_KEY),
    "get_records_by_external_ids": (
        Rule.ALL,
        "a live item's indexed copies; TieredRecordAuthorizer reads each and never admits one in the trash",
    ),
    "get_user_granted_records": (
        Rule.ALL,
        "per-user sync drops grants a user lost and deletes records nobody holds; a trashed record's grant goes too",
    ),
    "get_records_without_grants": (
        Rule.ALL, "a record nobody can read goes whether or not it is in the trash; the delete then follows the trash flag",
    ),
    "get_unseen_records_to_keep": (Rule.ALL, "reports trashed records on purpose, so a full sync never deletes them"),
    "get_file_record_by_id": (Rule.ALL, _BY_KEY),
    "get_record_by_path": (Rule.ALL, _SYNC_LOOKUP),
    "get_records_by_file_path": (
        Rule.ALL, "a delete reported by path only: a trashed record goes too once its item is gone",
    ),
    "get_record_key_by_external_id": (Rule.ALL, _SYNC_LOOKUP),
    "get_record_by_conversation_index": (Rule.ALL, _SYNC_LOOKUP),
    "get_record_by_issue_key": (Rule.ALL, _SYNC_LOOKUP),
    "find_slack_burst_record_by_ts": (Rule.ALL, _SYNC_LOOKUP),
    "get_records_by_record_type": (Rule.ALL, _SYNC_LOOKUP),
    "get_existing_record_keys": (Rule.ALL, "upsert pre-check by key"),
    "page_records_for_vector_membership_backfill": (Rule.ALL, "backfill walks every stored record"),
    "page_records_for_version_time": (Rule.ALL, "the version-time marking scan walks every stored record; it skips a trashed one itself"),
    "get_version_time_pending_page": (Rule.ALL, "the owed records from their index, trashed ones too: the runner removes a trashed record's marker without reading it"),
    "count_version_time_pending": (Rule.ALL, "counts the same index entries as get_version_time_pending_page"),
    "count_records_by_indexing_status": (
        Rule.ALL, "the gauge counts every record from the status index alone; an isDeleted filter would read every record",
    ),
    "get_virtual_record_ids_for_record_ids": (Rule.ALL, _BY_KEY),
    "get_virtual_record_holders": (
        Rule.ALL,
        "a deleted connector's shared content is handed to a holder; a trashed one needs it for a restore",
    ),
    "get_file_paths_for_records": (Rule.ALL, _BY_KEY + "; the code graph maps block owners to their paths"),
    "get_child_record_ids_by_relation_type": (Rule.ALL, _FK_NEIGHBOURS),
    "get_parent_record_ids_by_relation_type": (Rule.ALL, _FK_NEIGHBOURS),
    # The people a record names; returns no record.
    "get_record_people": (Rule.ALL, _STRUCTURE),
    "get_record_grants": (Rule.ALL, _STRUCTURE),
    "find_people_linked_to_records": (
        Rule.ALL, "people of records the caller already checked the reader may read (the access check is LIVE)",
    ),
    # The Author and Last modified by of records the caller already resolved; returns no record.
    "get_records_people_summary": (Rule.ALL, _STRUCTURE),
    # The CRM accounts a record belongs to (KG-13); returns no record.
    "get_record_organizations": (Rule.ALL, _STRUCTURE),
    "get_record_parent_adjacency": (
        Rule.ALL, _STRUCTURE + "; Location drops a trashed ancestor through the access check",
    ),
    "get_record_parent_info": (Rule.ALL, _STRUCTURE),
    "_get_kb_context_for_record": (Rule.ALL, _STRUCTURE),
    "is_record_folder": (Rule.ALL, _STRUCTURE),
    "is_record_descendant_of": (Rule.ALL, _STRUCTURE),
    "filter_linked_record_ids": (
        Rule.ALL,
        _STRUCTURE + ": whether each of the caller's records still hangs under a record group or parent; "
        "a trashed record's permissions are left as they were",
    ),
    "get_record_owner_source_user_email": (Rule.ALL, _STRUCTURE),
    "get_taxonomy_entities_for_record": (Rule.ALL, _STRUCTURE),
    "get_record_taxonomy_links": (
        Rule.ALL,
        _STRUCTURE + "; search_entities passes only records the user can open, and the label "
        "repair restores a trashed record's labels too, so a restore shows its own",
    ),
    "get_named_entities_for_record": (Rule.ALL, _STRUCTURE),
    "get_named_entity_mentions_in_records": (
        Rule.ALL, _STRUCTURE + "; search_by_entities passes only records list_accessible_entity_records returned",
    ),
    "get_named_entity_mentions_from_records": (
        Rule.ALL, _STRUCTURE + "; find_co_mentioned_entities passes only records list_accessible_entity_records returned",
    ),
    "get_named_entity_values_in_records": (
        Rule.ALL, _STRUCTURE + "; find_records_by_value passes only records it already permission-checked",
    ),
    "move_taxonomy_edges": (
        Rule.ALL, "a merge or migration moves a trashed record's edges too, so a restore finds them on the new node",
    ),
    "find_legacy_taxonomy_nodes": (
        Rule.ALL, "counts a trashed record's legacy edges, which migrate-legacy must move as well",
    ),
    "find_merged_taxonomy_nodes_with_edges": (
        Rule.ALL, "counts a trashed record's edges on a merged node, which the sweep must move as well",
    ),
    "get_record_path": (Rule.ALL, _STRUCTURE),
    "get_record_path_segments": (Rule.ALL, "storage path of a record the caller already resolved"),
    "get_records_in_delete_batch": (
        Rule.ALL,
        "restore reads the batch it brings back, and every record in it is in the trash",
    ),
    "get_purgeable_trashed_records": (
        Rule.ALL, "the purge reads only the trash: records past the retention, never a live one",
    ),
    "list_trashed_records": (
        Rule.ALL, "the Recently deleted page lists only the trash: what a user may restore, never a live record",
    ),
    "get_descendant_virtual_record_ids": (
        Rule.ALL,
        "a storage move takes every stored file under the folder, or a restored record would lose its content",
    ),
    "get_record_group_virtual_record_ids": (
        Rule.ALL,
        "a storage move takes every stored file under the group, or a restored record would lose its content",
    ),
    "count_connector_records_by_status": (Rule.LIVE, "progress counts; a trashed record is not waiting to be indexed"),
    "count_records_indexed_since": (
        Rule.ALL,
        "indexing speed for the progress estimate; a record trashed after it was indexed still was",
    ),
    "has_records_indexed_since": (
        Rule.ALL,
        "asks whether the source served the connector; a record trashed after it was indexed still shows it did",
    ),
    # Writes.
    "records_accept_indexed_copy": (Rule.ALL, "reads the records collection's schema, never a record"),
    "record_filter_indexes_ready": (Rule.ALL, "reads the store's index state, never a record"),
    "record_filter_access": (Rule.ALL, "reads the reader's grants on one connector, never a record"),
    "record_filter_estimate": (
        Rule.ALL, "a bounded count that only picks which filter drives a search; it returns no record",
    ),
    "record_filter_readable": (Rule.LIVE, "the reader's readable records, the record-filter engine's other driver"),
    "record_filter_matching": (
        Rule.ALL, "tests the live copies get_vrid_copies returned against a filter; it adds no record",
    ),
    "reindex_single_record": (Rule.WRITE, "refuses a deleted record"),
    "reindex_record_group_records": (Rule.WRITE, "walks with get_records_by_record_group"),
    "update_indexing_status_for_record_ids": (Rule.WRITE, ""),
    "update_record_fields_for_ids": (Rule.WRITE, "the request of a Force reindex, by id, whatever the record's status"),
    "get_waiting_record_page": (Rule.ALL, "the stranded sweep reads the waiting rows as get_documents_paginated did, trashed ones too; it skips a trashed one itself (is_live_record) where that matters"),
    "mark_waiting_records": (Rule.WRITE, "gives records that wait the marker and a numeric queue time, by key; it touches no other field"),
    "get_waiting_split_page": (Rule.ALL, "the same rows as get_waiting_record_page, read from the indexes of the three kinds the sweep can send; the sweep skips a trashed one itself"),
    "get_virtual_record_mappings_page": (Rule.ALL, "mapping rows, not records: the orphan sweep asks the trash separately (get_virtual_record_ids_in_use with DELETED)"),
    "get_records_with_refresh_intent": (Rule.LIVE, "the intent sweep's read leaves the trash out; it re-reads each record under its lease"),
    "lock_records": (Rule.ALL, "locks the rows a save is about to read, trashed ones too: a save restores them"),
    "claim_push_record": (Rule.WRITE, "claims a push of a live record only: a trashed record never matches"),
    "retag_push_record": (Rule.WRITE, "retags a live pushed record only"),
    "ensure_record_change_index": (Rule.WRITE, "creates an index; reads and writes no record"),
    "record_change_index_online": (Rule.WRITE, "reads an index state; reads no record"),
    "get_records_updated_since": (Rule.LIVE, "the projection sweep's change seek: live records of one connector and org"),
    "get_records_needing_projection": (Rule.LIVE, "the projection sweep's walk: live records of one connector and org"),
    "get_records_changed_since": (Rule.ALL, "the record index's change feed: a record that went to the trash is a change, which the index writes as a not-live tombstone"),
    "get_connector_record_keys": (Rule.ALL, "the record index's full pass: every record of the connector by key, trashed ones too, so the index can tombstone them"),
    "set_record_properties": (Rule.WRITE, "writes projected values onto a record the caller read live; on a trashed one they are inert"),
    "compare_and_set_record_fields": (Rule.WRITE, "writes only records still on the given contentRev"),
    "stage_states_delete_for_virtual_records": (
        Rule.WRITE,
        "deletes the pipeline stage states of virtual records no record references any more",
    ),
    "stage_state_org_for_virtual_record": (
        Rule.ALL,
        "reads pipeline stage states, not records: the org of content whose mapping lost it",
    ),
    "delete_parent_child_edge_to_record": (Rule.WRITE, ""),
    "batch_upsert_records": (Rule.WRITE, ""),
    "create_record_relation": (Rule.WRITE, ""),
    "batch_upsert_record_permissions": (Rule.WRITE, ""),
    "replace_record_permissions": (Rule.WRITE, "rewrites the permission and inherit edges of a record the caller resolved"),
    "link_record_to_group": (Rule.WRITE, "moves a record the caller resolved between record groups"),
    "upsert_record_under_parent": (Rule.WRITE, "moves a record the caller resolved under another parent"),
    "delete_records_and_relations": (Rule.WRITE, ""),
    "delete_record": (Rule.WRITE, ""),
    "delete_access_edges_of_missing_records": (Rule.WRITE, "a record in the trash is stored, so it keeps its edges"),
    "delete_record_by_external_id": (Rule.WRITE, "looks the record up with ALL; LIVE for a soft delete"),
    "remove_user_access_to_record": (Rule.WRITE, "looks the record up with ALL"),
    "remove_grants_on_records_owned_by": (Rule.WRITE, "takes the grants off trashed records too, so a restored one stays closed"),
    "delete_records_recursive": (Rule.WRITE, ""),
    "delete_single_record": (Rule.WRITE, ""),
    "soft_delete_records": (Rule.WRITE, "marks live records only"),
    "replace_record_refs": (Rule.WRITE, "stores what a saved record refers to; a trashed holder's references stay for its restore"),
    "restore_records": (Rule.WRITE, "all or nothing: only records still in the trash under the batch named"),
    "purge_trashed_records": (Rule.WRITE, "removes only records still in the trash and due, checked in the delete"),
    "record_purge_failure": (Rule.WRITE, "counts only on records still in the trash"),
    "delete_blocks_for_records": (Rule.WRITE, ""),
    "batch_upsert_node_relations": (Rule.WRITE, ""),
    "delete_record_entity_relations": (Rule.WRITE, "one record's own edges, whatever its state"),
    "replace_record_entity_relations": (Rule.WRITE, "one record's own edges, whatever its state"),
    "replace_records_entity_relations": (Rule.WRITE, "the records' own edges, whatever their state"),
}
