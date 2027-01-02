"""Every call site of a method that writes a record's status, and every transactional write of records, with what the
site means for the run (``record_diagnostics``) and, for a transactional writer, who runs it again when the records
schema refuses it and the provider aborts the transaction (``RecordSchemaNarrowError``).

``test_status_writer_sites.py`` walks ``backend/python/app`` and fails when a site is missing here, or listed and gone.
A site is keyed ``(file, enclosing function, called method)``.

Known limits of the scan (none occurs in the code today):

* a status key that is not the literal ``"indexingStatus"`` (a constant holding the name);
* raw query text sent from application code (that already breaks the rule against store clients in feature code);
* an entity's ``indexing_status`` assigned before a save: the save goes through ``batch_upsert_records``, which is a listed
  transactional writer, and ``_stamp_queued_at`` stamps the run fields from the stored record.
"""

from __future__ import annotations

# Classes
QUEUE = "QUEUE"  # becomes NOT_STARTED/QUEUED: continues an open run or starts one (the fragment, or the reference on the record held)
STATUS_VAR = "STATUS_VAR"  # the status is a variable: queue rule, failure stamp, or nothing, decided in the statement
ATTEMPT_START = "ATTEMPT_START"  # IN_PROGRESS for a new attempt (write_attempt_start)
FAILED = "FAILED"  # a terminal failure: failedAt
CAS = "CAS"  # a compare-and-set that passes through to a provider method that is itself a listed writer
START = "START"  # a run start whatever the stored status is
SINK_END = "SINK_END"  # the run ends with NOT_STARTED as the outcome: firstQueuedAt cleared
NO_RUN_FIELDS = "NO_RUN_FIELDS"  # changes a status field that is not the run's (within the same attempt, display, extraction)
QUEUE_NO_FILL = "QUEUE_NO_FILL"  # QUEUED without a fill (stale recovery, left unchanged here); readers fall back
DELEGATE = "DELEGATE"  # forwards to a listed provider method
DEAD = "DEAD"  # no caller

CLASSES = {QUEUE, STATUS_VAR, ATTEMPT_START, FAILED, CAS, START, SINK_END, NO_RUN_FIELDS, QUEUE_NO_FILL, DELEGATE, DEAD}

SITES: dict[tuple[str, str, str], str] = {
    ("events/events.py", "EventProcessor._persist_parsing_completed", "update_node_if_unchanged"): NO_RUN_FIELDS,
    ("events/events.py", "EventProcessor._write_page_count", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("services/parsing/wait_reason.py", "_write", "update_node_fields_if_match"): NO_RUN_FIELDS,  # the wait text, only while IN_PROGRESS
    ("services/parsing/wait_reason.py", "settle_wait_reason", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("events/events.py", "EventProcessor._restore_indexed_fields", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("events/events.py", "EventProcessor._reuse_finished_duplicate", "update_record_fields"): NO_RUN_FIELDS,
    ("events/processor.py", "Processor.process_image", "update_node"): NO_RUN_FIELDS,
    ("indexing_main.py", "_republish_stranded_records", "update_node"): NO_RUN_FIELDS,
    ("indexing_main.py", "_republish_refresh_intents", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("indexing_main.py", "recover_in_progress_records", "update_node"): QUEUE_NO_FILL,
    ("modules/indexing/duplicate_reconcile.py", "DuplicateReconciler.reconcile", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("events/events.py", "EventProcessor._put_back_kept_record", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("modules/indexing/run_copy.py", "write_while_held", "update_node"): DELEGATE,
    ("modules/indexing/page_limit.py", "_write_if_same_revision", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("modules/indexing/pdf_page_limit_audit.py", "_note", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("modules/indexing/replaced_content.py", "remove_from_search", "update_node_fields_if"): NO_RUN_FIELDS,  # AUTO_INDEX_OFF: no run is owed
    # A custom source's end: the status and its failure stamp are its callers'.
    ("modules/indexing/replaced_content.py", "write_while_read", "update_node_fields_if"): CAS,
    ("modules/indexing/replaced_content.py", "write_end", "update_node_fields_if"): CAS,
    ("modules/indexing/replaced_content.py", "clean_up_replaced_copy", "update_node_fields_if"): NO_RUN_FIELDS,  # the status is only a condition
    ("modules/indexing/duplicate_reconcile.py", "_retry_one", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("modules/indexing/connector_off_events.py", "GraphConnectorOffFilter._mark_connector_off", "update_nodes_fields_if_match"): NO_RUN_FIELDS,
    ("modules/indexing/connector_off_events.py", "GraphConnectorOffFilter._still_off_after_write", "update_nodes_fields_if_match"): NO_RUN_FIELDS,
    ("modules/indexing/duplicate_reconcile.py", "rearm_failed_reconcile", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("modules/transformers/sink_orchestrator.py", "SinkOrchestrator._update_indexing_status", "update_node_fields_if"): NO_RUN_FIELDS,
    ("modules/transformers/swap_commit.py", "SwapCommitter.commit", "update_node_fields_if"): NO_RUN_FIELDS,  # the sink's status fields, as in _update_indexing_status
    ("modules/transformers/swap_commit.py", "SwapCommitter._confirm_after_commit", "update_node_fields_if"): NO_RUN_FIELDS,  # the status is only a condition
    ("modules/transformers/swap_commit.py", "SwapCommitter._repoint_twins.one", "update_node_fields_if"): NO_RUN_FIELDS,  # the status is only a condition
    ("services/graph_db/arango/arango_http_provider.py", "ArangoHTTPProvider.update_queued_duplicates_status", "batch_update_nodes"): STATUS_VAR,
    ("services/graph_db/neo4j/neo4j_provider.py", "Neo4jProvider.update_queued_duplicates_status", "batch_update_nodes"): STATUS_VAR,
    ("connectors/api/router.py", "reindex_single_record", "reindex_single_record"): DELEGATE,
    ("connectors/api/router.py", "reindex_single_record", "compare_and_set_indexing_status"): CAS,
    ("connectors/api/router.py", "reindex_single_record", "update_indexing_status_for_record_ids"): STATUS_VAR,
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._process_record_body", "restore_records"): START,
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._reset_indexing_status_to_queued", "batch_update_nodes"): DEAD,
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.drop_indexed_copies", "update_nodes_fields_if_match"): QUEUE,
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._mark_queued_after_publish", "compare_and_set_indexing_status"): CAS,
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.queue_waiting_records", "compare_and_set_indexing_status"): CAS,
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._switch_off_waiting", "update_node_fields_if"): NO_RUN_FIELDS,  # ends the wait with AUTO_INDEX_OFF; the next queue starts a run
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.restore_trashed_records", "restore_records"): START,
    ("connectors/core/base/data_processor/storage_cleanup.py", "StorageCleanupHelper.reindex_one_holder", "compare_and_set_indexing_status"): CAS,
    ("connectors/core/base/data_store/graph_data_store.py", "GraphTransactionStore.restore_records", "restore_records"): DELEGATE,
    ("connectors/core/base/data_store/graph_data_store.py", "GraphDataStore.compare_and_set_indexing_status", "compare_and_set_indexing_status"): DELEGATE,
    ("connectors/services/event_service.py", "EventService._clear_status_before_publish", "update_indexing_status_for_record_ids"): STATUS_VAR,
    ("connectors/services/vector_store_rebuild.py", "_park_unsent", "update_nodes_fields_if_match"): NO_RUN_FIELDS,
    ("connectors/services/vector_store_rebuild.py", "_claim_parked", "update_nodes_fields_if_match"): QUEUE,
    ("connectors/services/vector_store_rebuild.py", "_reset_app", "reset_indexing_status_for_connector"): STATUS_VAR,
    ("connectors/sources/google/drive/team/connector.py", "GoogleDriveTeamConnector.reindex_records", "compare_and_set_indexing_status"): CAS,
    ("connectors/sources/localKB/api/kb_router.py", "restore_records", "restore_records"): START,
    ("connectors/sources/network_share/operations.py", "requeue_parked_records", "compare_and_set_indexing_status"): CAS,
    ("connectors/sources/salesforce/connector.py", "SalesforceConnector._chosen_by_hand", "compare_and_set_indexing_status"): CAS,
    ("events/events.py", "EventProcessor._orchestrate_via_services", "update_record_fields"): NO_RUN_FIELDS,
    ("events/events.py", "EventProcessor._cut_writer.write", "update_node_fields_if_match"): QUEUE,
    ("events/events.py", "EventProcessor._display_writer.write", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("events/events.py", "EventProcessor.update_record_fields", "write_attempt_start"): ATTEMPT_START,
    ("events/events.py", "EventProcessor._check_duplicate_by_md5", "update_record_fields"): QUEUE,
    ("events/events.py", "EventProcessor._attach_to_finished_twin", "update_record_fields"): NO_RUN_FIELDS,
    ("events/events.py", "EventProcessor._dispatch_event", "update_record_fields"): ATTEMPT_START,
    ("indexing_main.py", "_sweep_queued_records_for_inactive_connectors", "update_node"): NO_RUN_FIELDS,
    ("migrations/file_type_requeue/migration.py", "_walk_connector", "transition_unsupported"): STATUS_VAR,
    ("modules/indexing/points_repair.py", "_requeue", "compare_and_set_indexing_status"): CAS,
    ("migrations/file_type_requeue/migration.py", "_move_and_send", "transition_unsupported"): STATUS_VAR,
    ("migrations/gitlab_system_notes_requeue.py", "_move_and_send", "compare_and_set_indexing_status"): CAS,
    ("modules/pipeline/duplicates.py", "_promote", "update_queued_duplicates_status"): STATUS_VAR,
    ("modules/pipeline/owed_repair.py", "_mark", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("modules/pipeline/followers.py", "FollowerEnrichment.reowe_finalised_copies", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("modules/pipeline/state.py", "GraphHeadlineStatusWriter.set_headline", "compare_and_set_record_fields"): STATUS_VAR,
    ("modules/transformers/sink_orchestrator.py", "SinkOrchestrator.index", "batch_update_nodes"): SINK_END,
    ("services/messaging/kafka/handlers/entity.py", "EntityEventService._handle_app_disabled", "reset_indexing_status_for_connector"): STATUS_VAR,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler.on_message_abandoned", "compare_and_set_indexing_status"): CAS,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._note_outage_wait", "update_node_fields_if_match"): NO_RUN_FIELDS,  # the waiting text and queue time, only while the record is still QUEUED
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._set_aside", "update_node_fields_if_match"): QUEUE,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._switch_off_again", "update_nodes_fields_if_match"): NO_RUN_FIELDS,  # back to AUTO_INDEX_OFF
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._defer_for_rate_limit", "__update_document_status"): FAILED,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._index_from_blob._fail", "__update_document_status"): FAILED,
    # A symbols-only record a vector rebuild reset to NOT_STARTED goes back to COMPLETED, only while it is still what the event read.
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._index_from_blob", "update_node_fields_if_match"): NO_RUN_FIELDS,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._refuse_too_large", "__update_document_status"): FAILED,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler.on_message_abandoned", "__update_document_status"): FAILED,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler.on_recovery_exhausted", "__update_document_status"): FAILED,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler.process_event", "__update_document_status"): FAILED,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler.process_event", "update_node_fields_if_match"): QUEUE,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._propagate_primary_failure_to_queued_duplicates", "update_queued_duplicates_status"): STATUS_VAR,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._trigger_next_queued_duplicate", "update_queued_duplicates_status"): STATUS_VAR,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler.on_message_abandoned", "update_queued_duplicates_status"): STATUS_VAR,
}

# Writers of status fields that pass their status in a keyword or a variable through a private helper, by name.
# (enclosing function suffix) -> class; the helper body carries the rule.
HELPER_WRITERS: dict[tuple[str, str], str] = {
    # builds the record the upload route writes (a new record: it starts its run); tests/unit/events/test_record_diagnostics_call_sites.py
    ("services/chat_attachments/uploads.py", "attachment_record_doc"): START,
    ("modules/transformers/sink_orchestrator.py", "sink_only_end_fields"): SINK_END,
    ("services/messaging/kafka/handlers/record.py", "requeue_updates"): QUEUE,
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler.__update_document_status"): FAILED,
    ("events/processor.py", "Processor._mark_record"): FAILED,
    ("events/events.py", "EventProcessor.mark_record_status"): ATTEMPT_START,
    ("modules/indexing/rate_limit_deferral.py", "deferral_updates"): QUEUE,
    ("services/messaging/kafka/handlers/entity.py", "EntityEventService._requeued_fields"): QUEUE,
}

# Transactional writers of records: who runs the whole transaction again after a RecordSchemaNarrowError.
RETRY = "retry_on_deadlock"  # the public entry point is decorated; the helper below runs inside it
EXECUTE = "execute_in_transaction"  # the block is passed to GraphDataStore.execute_in_transaction
LOOP = "own_loop"  # a loop beside the writer, named in the note, runs the whole transaction again when it meets a conflict
RUN = "run_again"  # a plain transaction block whose error propagates to its caller (sync run or message consumer), which runs the unit again

TX_OWNERS: dict[tuple[str, str], tuple[str, str]] = {
    # data_source_entities_processor: every helper is reached from a public entry decorated with retry_on_deadlock
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._handle_parent_record"): (RETRY, "on_new_records / on_updated_record entries"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._handle_related_external_records"): (RETRY, "on_new_records"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._reparent_orphans"): (RETRY, "on_new_records"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._collect_orphans"): (RETRY, "on_new_records"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._handle_new_record"): (RETRY, "on_new_records"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._handle_updated_record"): (RETRY, "on_new_records"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.on_updated_record_permissions"): (RETRY, "itself"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._process_record"): (RETRY, "on_new_records"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._process_record_body"): (RETRY, "on_new_records"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._reset_indexing_status_to_queued"): (RUN, "dead: no caller"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.drop_indexed_copies"): (RUN, "the per-user sync: the error fails the run, and the next run enters per-user mode again (its marker moves last)"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.on_pushed_record"): (RUN, "the push request: the error propagates to the API caller, which sends it again"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.settle_commenters_partial"): (RUN, "commenter_backfill.py CommenterBackfill.run: the error ends the pass before its cursor passes the page, and the next sync's pass settles that page again"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.on_record_metadata_update"): (RETRY, "itself"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._move_records"): (RETRY, "itself"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.restore_trashed_records"): (RETRY, "itself"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.on_records_detached_from_parent"): (RETRY, "itself"),
    # after a crash: the feed whose "removed" entry led to it, or the undecided list, which moves on only after this write
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.forget_record_place"): (RETRY, "itself"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.hide_placeholder"): (RETRY, "itself"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor._detach_live_children"): (RETRY, "itself"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "DataSourceEntitiesProcessor.batch_upsert_records"): (RETRY, "itself"),
    ("connectors/core/base/data_store/graph_data_store.py", "GraphTransactionStore.restore_records"): (DELEGATE, "the caller of the transaction store"),
    ("connectors/core/base/data_store/graph_data_store.py", "GraphTransactionStore.batch_upsert_records"): (DELEGATE, "the caller of the transaction store"),
    # an empty conditional write that locks the record for the classify write (modules/transformers/graphdb.py)
    ("connectors/core/base/data_store/graph_data_store.py", "GraphTransactionStore._lock_rows"): (DELEGATE, "the caller of _keep_content_stored_since or lock_stored_records"),
    ("connectors/core/base/data_store/graph_data_store.py", "GraphTransactionStore.lock_record_if_present"): (DELEGATE, "the caller of the transaction store"),
    ("connectors/core/sql/sync_lifecycle.py", "SqlSyncLifecycleMixin._move_renamed_tables"): (EXECUTE, "sync_lifecycle.py execute_in_transaction"),
    ("connectors/core/sql/sync_lifecycle.py", "SqlSyncLifecycleMixin._move_renamed_columns"): (EXECUTE, "sync_lifecycle.py execute_in_transaction"),
    ("connectors/core/base/data_store/graph_data_store.py", "GraphTransactionStore.lock_nodes"): (DELEGATE, "the caller of the transaction store"),
    ("connectors/sources/custom_source/doors.py", "Doors.open.mark"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors.open.write"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors.open.done"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors.settle_pen.page"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors.settle_pen.drop"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors._take_back.page"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors.give_back.page"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors.remove.work"): (EXECUTE, "doors.py Doors._write"),
    ("connectors/sources/custom_source/doors.py", "Doors._person"): (EXECUTE, "doors.py Doors._write, which every caller runs in"),
    ("connectors/sources/custom_source/graph_writes.py", "_locked_grants"): (LOOP, "writer.py Writer._attempts"),
    ("connectors/sources/custom_source/old_text.py", "hide_items"): (EXECUTE, "doors.py Doors._write, old_text.py drain, graph_data_store.py _hide_old_texts; for a push writer.py Writer._attempts"),
    ("connectors/sources/custom_source/people.py", "recheck"): (LOOP, "writer.py Writer._attempts"),
    ("connectors/sources/custom_source/writer.py", "Writer._write_item"): (LOOP, "writer.py Writer._attempts"),
    ("connectors/sources/gitlab/repos.py", "ReposSync._write_date_patches"): (EXECUTE, "repos.py execute_in_transaction"),
    ("connectors/sources/gitlab/repos.py", "ReposSync._backfill_sizes"): (RUN, "the next run whose head moved: a failed write leaves no content tip, so that run fetches with none and back-fills again"),
    ("connectors/sources/gitlab/repos.py", "ReposSync._move"): (RUN, "the sync run: a failed move fails the page write, so the run keeps no checkpoint and the next run moves the records again"),
    ("connectors/sources/notion/connector.py", "NotionConnector._detach_placeholder_children"): (EXECUTE, "notion connector execute_in_transaction"),
    ("connectors/sources/notion/connector.py", "NotionConnector._rehome_children.rehome"): (EXECUTE, "notion connector execute_in_transaction"),
    ("connectors/sources/postgres/connector.py", "PostgreSQLConnector._rename_tables"): (EXECUTE, "postgres connector execute_in_transaction"),
    ("connectors/sources/postgres/connector.py", "PostgreSQLConnector._rename_column_records"): (EXECUTE, "postgres connector execute_in_transaction"),
    ("connectors/sources/salesforce/hidden_values.py", "empty_hidden_values"): (RUN, "the next sync: connector.py _note_hidden marks a kind only after this went through, and until then every sync does it again"),
    ("modules/indexing/derived_data.py", "hold_text"): (DELEGATE, "its callers, each listed here"),
    ("modules/named_entities/graph_writer.py", "NamedEntityGraphWriter._reconcile_edges"): (LOOP, "graph_writer.py NamedEntityGraphWriter._with_retry"),
    ("modules/transformers/graphdb.py", "GraphDBTransformer.link_organizations.replace_links"): (EXECUTE, "graphdb.py execute_idempotent_in_transaction"),
    ("modules/transformers/graphdb.py", "GraphDBTransformer.apply"): (RUN, "the indexing message: the error is classified transient (services/messaging/error_classifier.py) and the handler reverts the record to QUEUED and the consumer redelivers; tests/unit/services/messaging/test_record_handler.py"),
    ("modules/transformers/graphdb.py", "GraphDBTransformer._write_record_metadata"): (RUN, "the indexing message: the error is classified transient (services/messaging/error_classifier.py) and the handler reverts the record to QUEUED and the consumer redelivers; tests/unit/services/messaging/test_record_handler.py"),
}
OWNERS = {RETRY, EXECUTE, LOOP, RUN, DELEGATE}
