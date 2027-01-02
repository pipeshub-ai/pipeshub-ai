"""Every place the backend writes a ``reason`` is listed here, and the UI's handling of the texts is pinned.

The scan reads all of ``app/`` (a few trees that are not about records are left out, see ``NOT_RECORDS``) for every form a
writer can take: a dict key (a literal, or a name that holds ``"reason"``), a subscript or attribute assignment, a ``reason=``
keyword (``update(reason=...)``, ``dict(reason=...)``, a status writer's argument) and a query text that sets it. A writer in a
file or form that is not listed, or one more than listed, fails until someone decides what the UI does with its text: it
shows a wait text only while the record is queued or in progress, and hides every other reason there.
"""
from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

from app import edition
from app.utils import user_errors

APP = Path(__file__).resolve().parents[2] / "app"
FRONTEND = Path(__file__).resolve().parents[4] / "frontend" / "lib" / "utils"

# Trees whose ``reason`` is not a record's field (agent tools, the harness, connector API replies, telemetry, the platform
# events' field descriptions) or that exist in one build only.
NOT_RECORDS = (
    "agents/", "agent_loop_lib/", "harness/", "control_plane/", "toolsets/", "telemetry", "plugins/telemetry/",
    "platform_events/catalog.py", "connectors/sources/localKB/",
    "connectors/api/", "sandbox/", "capacity/", "core/", "utils/query_decompose", "utils/streaming", "utils/chat_helpers",
    "modules/retrieval",
    "ee/",  # a separately licensed tree: its writers sit outside this shared inventory
)
_STATUS_CALL = re.compile(r"update|set|reset|write|mark|requeue|persist|status|fields|dict", re.IGNORECASE)
_QUERY_WRITE = re.compile(r"(\breason\s*:|\.reason\s*=|\bSET\b[^;]*\breason\b)")
_QUERY_VERB = re.compile(r"UPDATE|SET|MERGE|WITH|INSERT")

# What this build adds comes from ``edition.extra_reason_writers()``; the rest is listed here.
# (file under app/, form, the value written) -> how many such writers the file has. At most; a file may lose one without a change
# here. A value that changes at an existing writer is a new entry, so it has to be looked at.
WRITERS: dict[tuple[str, str, str], int] = {
    ('ai_mode/funnel.py', 'attribute', 'reason'): 1,  # ModelNotLocalError's refusal, worded by the settings check; never a record's
    ('api/middlewares/auth.py', 'attribute', 'reason'): 1,
    ('api/middlewares/turn_gate.py', 'keyword', "'turn_gate_full'"): 1,  # a log field of the 503 a full worker answers, never a record's
    ('api/routes/agent.py', 'dict', "(MCPFailureReason.UNAUTHORIZED if entry['problem'] == 'not_connected' else MCPFailureReason.ERROR).value"): 1,
    ('api/routes/agent.py', 'dict', "failure.get('reason')"): 1,
    ('api/routes/agent.py', 'keyword', "'schema_rejected'"): 1,
    ('api/routes/agent.py', 'keyword', "'schema_rejected' if rejection is not None else None"): 1,
    ('api/routes/chatbot.py', 'dict', 'outcome.reason'): 1,
    ('api/routes/health.py', 'dict', 'error[:_PROVIDER_REASON_MAX_CHARS]'): 1,
    ('api/routes/health.py', 'dict', 'shown'): 3,
    ('api/routes/local_repos.py', 'dict', "r.get('reason')"): 1,
    ('api/routes/mcp_servers.py', 'keyword', "'provider_error'"): 1,
    ('api/routes/mcp_servers.py', 'keyword', 'reason'): 1,
    ('api/routes/mcp_servers.py', 'keyword', "response['error']"): 1,
    ('api/routes/parsing.py', 'dict', "'cpu_lane'"): 1,
    ('api/routes/parsing.py', 'dict', "'max_concurrent'"): 1,
    ('api/routes/parsing.py', 'dict', "'memory'"): 1,
    ('api/routes/parsing.py', 'dict', 'DOCLING_UNAVAILABLE_REASON'): 1,
    ('api/routes/parsing.py', 'dict', 'AI_SETTINGS_UNAVAILABLE_REASON'): 1,  # a key of a 424 answer's details, not a record's reason
    ('api/routes/parsing.py', 'dict', "'parse_pool'"): 1,  # the 429's error detail; the indexing side shows the capacity wait
    ('api/routes/parsing.py', 'dict', "'pod_memory'"): 1,  # the 429's error detail (the pod has no memory for it now); retried like the pool's
    ('api/routes/parsing.py', 'dict', "'paid_calls_unavailable'"): 1,  # a 424 answer's detail the indexing side retries on; never a record's reason
    ('api/routes/parsing.py', 'dict', 'reason'): 1,  # the detail of a 422 refusal of a paid call, named by the paid-call error contract
    ('api/routes/search.py', 'dict', "'ai_mode_unavailable'"): 1,  # a log field: the rewrite skipped for an unreadable mode
    ('api/routes/skills.py', 'dict', 'r'): 2,  # why an imported package leaves a file out: the import preview's answer, never a record's
    ('api/routes/toolsets.py', 'keyword', "'auth_failed'"): 1,
    ('api/routes/toolsets.py', 'keyword', "'missing_parameters'"): 1,
    ('api/routes/toolsets.py', 'keyword', "'provider_error'"): 1,
    ('api/routes/toolsets.py', 'keyword', "'server_error'"): 2,  # request-failure log fields (a store outage too); never a record's
    ('api/routes/toolsets.py', 'keyword', "'toolset_setup_error'"): 1,
    ('api/routes/toolsets.py', 'keyword', 'err_param'): 1,
    ('api/routes/toolsets.py', 'keyword', 'type(e).__name__'): 1,
    ('config/configuration_service.py', 'dict', 'grant.reason'): 1,  # the audit line of an explicit replacement; never a record's
    ('config/configuration_service.py', 'dict', 'unreadable.reason'): 1,  # the same audit line: why the replaced value was unreadable
    ('config/recover_main.py', 'dict', 'reason'): 1,  # the recover command's quarantine record of an unreadable value
    ('connectors/core/base/content_cache/types.py', 'keyword', "getattr(record, 'reason', None)"): 1,  # the stored reason as the listing reads it; never written to a record
    ('connectors/core/base/data_processor/data_source_entities_processor.py', 'attribute', 'existing_record.reason'): 2,  # the stored text, kept with the stored status by a save that indexes nothing
    ('connectors/core/sync/resume_claim.py', 'dict', 'self.skew_reason()'): 1,  # the boot_resume component's /health reason (the pod's clock is outside the supported envelope); not a record's
    ('connectors/core/base/data_processor/data_source_entities_processor.py', 'attribute', 'reason'): 1,
    ('connectors/core/base/data_processor/data_source_entities_processor.py', 'dict', 'FOLDER_CHANGED_DURING_DELETE_MESSAGE'): 2,
    ('connectors/core/base/data_processor/data_source_entities_processor.py', 'dict', 'None'): 3,  # cleared when indexing is switched off for a record, and when one is put back in line
    ('connectors/core/base/data_processor/data_source_entities_processor.py', 'dict', 'str(e)'): 1,
    ('connectors/core/base/data_processor/data_source_entities_processor.py', 'keyword', 'row.reason'): 1,  # a stored row's view for the save's decision; never written to a record
    ('connectors/core/base/data_processor/storage_cleanup.py', 'attribute', "f'handover could not run: {_text_of(e)}'"): 1,
    ('connectors/core/base/data_processor/storage_cleanup.py', 'attribute', "f'storage delete failed: {_text_of(e)}'"): 1,
    ('connectors/core/base/data_processor/storage_cleanup.py', 'attribute', "f'{result.failed} shared virtual record(s) were not handed over'"): 1,
    ('connectors/core/base/token_service/token_refresh_service.py', 'attribute', "'adopted'"): 1,
    ('connectors/core/base/token_service/token_refresh_service.py', 'attribute', "'superseded'"): 1,
    ('connectors/core/base/token_service/token_refresh_service.py', 'keyword', "'access_token_rejected'"): 1,
    ('connectors/core/base/token_service/toolset_token_refresh_service.py', 'attribute', "'adopted'"): 1,
    ('connectors/core/base/token_service/toolset_token_refresh_service.py', 'attribute', "'superseded'"): 1,
    ('connectors/services/vector_store_rebuild.py', 'dict', 'CONNECTOR_OFF'): 1,  # a claimed record whose event was not sent is parked again
    ('connectors/sources/gitlab/repos.py', 'attribute', 'too_large_reason()'): 1,  # a file over the size limit: metadata only, never queued (AUTO_INDEX_OFF)
    ('connectors/sources/gitlab/repos.py', 'attribute', 'refused'): 1,  # the indexer's own "file type not supported" text, stored at sync: an outcome, not a wait
    ('connectors/services/event_service.py', 'keyword', 'admission.value'): 1,
    ('connectors/services/vector_cleanup_events.py', 'subscript', 'reason'): 1,
    ('connectors/sources/box/connector.py', 'dict', 'e.code'): 1,
    ('connectors/sources/box/connector.py', 'dict', "redact_error_for_log(response.message or response.error or '', max_len=200)"): 1,
    ('connectors/sources/box/connector.py', 'keyword', '_NOBODY_TO_FETCH_AS'): 1,  # why nobody could fetch a file: shown on a FAILED record and to whoever opens it, hidden while it is queued
    ('connectors/sources/custom_source/problems.py', 'dict', "record.get('reason')"): 1,  # a copy for the answer of /status and /problems, in memory: a stored reason shown to the sender, never written to a record
    ('connectors/sources/custom_source/sweep.py', 'dict', 'hold.reason'): 1,  # why a full sync is held: kept on the session and answered about it, never written to a record
    ('connectors/sources/custom_source/sweep.py', 'subscript', "session.counts.get('reason', 'error')"): 1,  # why a full sync failed: the answer about a session, never written to a record
    ('connectors/sources/github_teams/git_source.py', 'attribute', 'reason'): 1,
    ('connectors/sources/github_teams/comments.py', 'keyword', '_NOT_OF_THIS_REPOSITORY'): 1,  # why a linked file of another repository has no content: shown on the FAILED record and to whoever opens it, hidden while it is queued
    ('connectors/sources/github_teams/repos.py', 'attribute', 'too_large_reason(size)'): 1,
    ('connectors/sources/google_cloud_storage/connector.py', 'keyword', '_problem_reason(code)'): 1,  # a log field: why init skipped a bucket
    ('connectors/sources/google_cloud_storage/connector.py', 'keyword', 'reason'): 1,  # a log field: why a sync skipped a bucket or folder
    # The repository store's refusals and commit outcome. None of them writes a record: each is a row of the push endpoint's ``rejected`` list
    # (``insufficient_space``, ``invalid_path``: why one pushed file was refused, said to the client), or the repository's own commit state
    # (``commit_reason``, written to the manifest's meta and read back by ``commit_status``). A record's ``indexingStatus``/``reason`` pair and its
    # parked flag are not involved, so there is no sanctioned record writer to go through, and the UI never shows them as a record's wait text.
    ('connectors/sources/local_repo/store.py', 'dict', "'insufficient_space'"): 2,
    ('connectors/sources/local_repo/store.py', 'dict', 'None'): 2,                         # the commit state's reason when none is recorded (idle, and a queued commit whose repository went under the read)
    ('connectors/sources/local_repo/store.py', 'dict', "get('commit_reason', '') or None"): 1,
    ('connectors/sources/local_repo/store.py', 'attribute', 'reason'): 1,
    ('connectors/sources/local_repo/store.py', 'dict', "'ignored'"): 1,
    ('connectors/sources/local_repo/store.py', 'dict', "'invalid_path'"): 2,                      # a path or entry the push refused: a row of the client's reply, never a record
    ('connectors/sources/local_repo/store.py', 'dict', "'too_large'"): 1,
    ('connectors/sources/local_repo/store.py', 'dict', "'too_many_files'"): 1,
    ('connectors/sources/local_repo/store.py', 'dict', 'exc.reason'): 4,
    ('connectors/sources/local_repo/store.py', 'dict', 'reason'): 1,
    ('connectors/sources/microsoft/common/outlook_folders.py', 'dict', "'changed'"): 1,  # Graph's own mark on a mail that left the folder; never a record's
    ('connectors/sources/notion/connector.py', 'keyword', 'reason'): 1,  # a log field: why a sync left part of Notion unread; never a record's
    ('connectors/sources/s3/base_connector.py', 'keyword', '_skip_reason(code)'): 1,  # a log field: why init skipped a bucket
    ('connectors/sources/s3/base_connector.py', 'keyword', 'reason'): 1,  # a log field: why a sync skipped a bucket or folder
    ('connectors/sources/salesforce/api_errors.py', 'keyword', 'reason'): 1,  # why Salesforce gave no content, told to whoever opens the record; the record handler writes it to one that failed, or that waits with a time
    ('connectors/sources/salesforce/connector.py', 'keyword', "'describe_malformed'"): 2,  # a log field: why a sync registered no custom field; never a record's
    ('connectors/sources/salesforce/connector.py', 'keyword', "'describe_unread'"): 1,  # a log field, as above
    # Why a file has no content (Salesforce refuses it to the connected user): shown on the FAILED record and to whoever opens it,
    # hidden while it is queued. The sync stores it with FAILED, or the indexer does from the refused download's detail.
    ('connectors/sources/salesforce/connector.py', 'attribute', 'FILE_REFUSED'): 1,
    ('connectors/sources/salesforce/connector.py', 'keyword', 'FILE_REFUSED'): 1,
    ('connectors/sources/salesforce/connector.py', 'keyword', 'refusal'): 1,
    ('connectors/sources/web/connector.py', 'keyword', 'failed_page_reason(site_status)'): 1,
    ('connectors/sources/web/connector.py', 'keyword', 'reason'): 1,
    ('connectors/sources/web/connector.py', 'keyword', 'reason or failed_page_reason(status_code)'): 1,
    ('connectors/sources/zendesk/connector.py', 'keyword', 'reason'): 1,  # a log field: which step of the account time zone read failed; never a record's
    ('events/events.py', 'dict', 'None'): 2,
    ('events/events.py', 'dict', 'RETRY_SCHEDULED'): 1,
    ('events/events.py', 'dict', "record.get('reason')"): 1,
    ('events/events.py', 'keyword', "'duplicate'"): 1,
    ('events/events.py', 'keyword', "'metadata_file'"): 1,
    ('events/events.py', 'keyword', "'not_admitted'"): 1,
    ('events/events.py', 'keyword', 'exc.reason'): 1,
    ('events/events.py', 'keyword', 'signed_file_without_content()'): 1,  # a final refusal, like the file's below
    # Both final, so the UI hides them while a record is queued: FAILED for work that isn't admitted, FILE_TYPE_NOT_SUPPORTED for a
    # file that can't be read (binary_text_file, or the message of UnsupportedFormatError).
    ('events/events.py', 'keyword', 'refusal'): 2,
    ('events/events.py', 'subscript', 'reason'): 1,
    ('events/processor.py', 'dict', 'reason'): 1,  # a picture read with the local OCR: EMPTY with why, a final state
    ('events/processor.py', 'keyword', "'code_file_skipped'"): 1,
    ('events/processor.py', 'keyword', 'reason'): 1,
    ('events/processor.py', 'subscript', "''"): 1,
    ('events/processor.py', 'subscript', 'reason'): 1,
    ('indexing_main.py', 'dict', 'CONNECTOR_OFF'): 3,
    ('indexing_main.py', 'dict', 'CONNECTOR_REMOVED'): 1,
    ('indexing_main.py', 'dict', 'None'): 1,  # the stranded sweep releases a manual connector's parked records (clears CONNECTOR_OFF)
    ('indexing_main.py', 'dict', 'RECOVERY_REQUEUED'): 2,
    ('indexing_main.py', 'dict', 'RECOVERY_RETRY'): 1,
    ('indexing_main.py', 'dict', 'verdict.reason'): 1,  # a log field: why stored-record retention paused (untagged, stale); never a record's
    ('indexing_main.py', 'subscript', 'refresh_intent.REFRESH_EXPIRED_REASON'): 1,
    ('migrations/code_path_scope_migration.py', 'dict', "'rows remain that the backfill cannot fill'"): 1,
    # The GitLab re-index migration's skip and failure log lines; never a record's reason.
    ('migrations/gitlab_system_notes_requeue.py', 'keyword', "'no_lease'"): 1,
    ('migrations/gitlab_system_notes_requeue.py', 'keyword', "'state_unreadable'"): 3,
    ('migrations/gitlab_system_notes_requeue.py', 'keyword', "'switched_off'"): 1,
    ('models/entities.py', 'dict', 'self.reason'): 1,
    ('models/entities.py', 'keyword', "arango_base_record.get('reason')"): 2,
    ('modules/citation_verifier/indexed_events.py', 'dict', "'not_sent'"): 1,  # a log field (a recordIndexed event that was not published), never a record's; not shown
    ('modules/citation_verifier/indexed_events.py', 'dict', "'timeout'"): 1,
    ('modules/citation_verifier/verifier.py', 'dict', 'reason'): 2,  # a log field (why a citation is malformed), never a record's; not shown
    ('modules/code_graph/edge_build_runner.py', 'dict', 'type(exc).__name__'): 1,  # a log field (the exception class of a build that is waiting for memory or disk), never a record's; not shown
    ('modules/code_graph/edge_build_runner.py', 'keyword', 'str(exc)'): 1,
    # Why a dashboard's tile shows no number, a word of its answer (evaluate, and a description); never a record's.
    ('modules/dashboards/evaluator.py', 'dict', "'needs_repair'"): 1,
    ('modules/dashboards/evaluator.py', 'dict', 'result.reason'): 1,
    ('modules/dashboards/evaluator.py', 'dict', 'why'): 1,
    # The same word kept in a report of a dashboard, and why a report is its maker's alone; never a record's.
    ('modules/dashboards/report.py', 'dict', "answered['reason']"): 1,
    ('modules/dashboards/report.py', 'dict', "tile['reason']"): 1,
    ('modules/dashboards/report.py', 'dict', "'zero'"): 1,
    ('modules/dashboards/report.py', 'dict', "'parents_not_named'"): 1,
    ('modules/dashboards/report.py', 'dict', "'no_records'"): 1,
    ('modules/dashboards/report.py', 'dict', "'too_many_records'"): 1,
    ('modules/indexing/connector_off_events.py', 'dict', 'CONNECTOR_OFF'): 1,
    ('modules/indexing/connector_off_events.py', 'dict', "written_fields['reason']"): 1,
    ('modules/indexing/deleted_org.py', 'dict', 'ORG_DELETED_REASON'): 1,
    ('modules/indexing/page_limit.py', 'keyword', 'pdf_over_page_limit(pages)'): 1,
    ('modules/indexing/page_limit.py', 'keyword', 'refuse.reason'): 1,
    ('modules/indexing/page_limit.py', 'subscript', 'reason'): 1,
    ('modules/indexing/page_limit.py', 'subscript', "snapshot['reason']"): 1,
    ('modules/indexing/record_diagnostics.py', 'text', 'A ``SET`` clause for a Cypher statement that writes the stat'): 1,
    ('modules/indexing/rate_limit_deferral.py', 'dict', 'reason'): 1,
    ('modules/indexing/rate_limit_deferral.py', 'dict', 'None'): 1,  # clears the wait text when a hold ends
    ('modules/indexing/rate_limit_deferral.py', 'keyword', "''"): 1,  # the same clearing: replaced by None before it is written
    ('modules/indexing/replaced_content.py', 'dict', 'None'): 1,  # cleared when a record's text was taken away
    ('modules/indexing/scope_sweep_loop.py', 'dict', "'graph_store_has_no_stamp_graph'"): 1,  # a log field: why the scope sweep did not start
    ('modules/named_entities/strategies/agent/tools.py', 'dict', "'finish_ok'"): 1,
    ('modules/named_entities/strategies/agent/tools.py', 'dict', "reason or 'done'"): 1,
    ('modules/named_entities/strategies/agentic.py', 'dict', 'None'): 1,
    ('modules/named_entities/strategies/agentic.py', 'subscript', "'finish_ok'"): 1,
    ('modules/named_entities/strategies/agentic.py', 'subscript', "'no_progress'"): 1,
    ('modules/ocr/cpu_chain.py', 'dict', 'check.reason'): 1,  # a log field: why the Hindi check left pages unchecked
    ('modules/ocr/render.py', 'attribute', 'reason'): 1,  # PageNotRead's cause, named on the page; never a record's
    ('modules/ocr/render.py', 'dict', 'verdict.reason'): 1,  # classify's verdict sent back by the pdfium process
    ('modules/ocr/selection.py', 'dict', 'status.reason'): 1,  # a log field: why the optional backend is not ready
    ('modules/ocr/text_layer.py', 'attribute', 'reason'): 1,  # TextLayerError's cause (timed_out, failed), never a record's
    ('modules/parsers/excel/excel_parser.py', 'dict', 'detail'): 1,
    ('modules/parsers/excel/workbook_model.py', 'attribute', 'reason'): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'gutter window too narrow'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'gutter x out of page bounds'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'gutter x outside raster'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'no plateau found'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'no reference columns'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'page too small or empty'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'page too sparse to trust projection'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'peak below absolute or ratio floor'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'peak core narrower than min gutter width'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'peak core wider than max gutter width'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'raster empty'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'raster too small'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'too few middle-spanning lines'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "'too few valid words'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', "f'raster failed: {e!r}'"): 1,
    ('modules/parsers/pdf/opencv_layout_analyzer.py', 'dict', 'hard_reject_reason'): 1,
    # the table-structure shadow's job records and measurement lines (a table's route), never a record's field
    ('modules/parsers/pdf/table_hybrid_flow.py', 'dict', "'none'"): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'dict', "failure or 'none'"): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'dict', 'reason'): 2,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'keyword', "'collect_error'"): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'keyword', 'why'): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'subscript', "'budget'"): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'subscript', "'cap_hit'"): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'subscript', "'malformed'"): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'subscript', "'page_too_large'"): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'subscript', "'spool_full'"): 2,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'subscript', 'plan.reason'): 1,
    ('modules/parsers/pdf/table_hybrid_flow.py', 'subscript', 'reason'): 1,
    ('modules/parsers/pdf/page_ocr.py', 'dict', "'ai_mode'"): 1,  # a log field: page OCR skipped for the AI mode
    ('modules/parsers/pdf/page_ocr.py', 'dict', "'model_returned_no_text'"): 1,  # a log line's field, never a record's
    ('modules/parsers/pptx/chat_presentation.py', 'attribute', 'reason'): 1,
    ('modules/pipeline/coordinator.py', 'keyword', 'reason'): 3,
    # the owed duplicate copies' enrichment outcome (a copy is COMPLETED, indexed: the reason says why its enrichment is skipped, failed or
    # given up, never a wait, so the UI hides it while the record is queued or in progress)
    ('modules/pipeline/followers.py', 'dict', 'None'): 1,
    ('modules/pipeline/followers.py', 'dict', "document.get('reason')"): 1,
    ('modules/pipeline/followers.py', 'subscript', 'enrichment_failed_reason(reason)'): 1,
    ('modules/pipeline/followers.py', 'subscript', 'None'): 1,
    ('modules/pipeline/followers.py', 'subscript', 'reason'): 1,
    ('modules/pipeline/ingress.py', 'dict', 'ai_mode_reason(skipped)'): 1,  # on the embed stage once done: never a wait
    ('modules/pipeline/models.py', 'keyword', 'None'): 1,
    ('modules/pipeline/models.py', 'keyword', 'reason'): 4,
    ('modules/pipeline/models.py', 'keyword', "reason or f'Waiting for {MODEL_BUDGET}: the model gateway refused the call for budget'"): 1,
    ('modules/pipeline/state.py', 'subscript', 'None'): 1,
    ('modules/pipeline/state.py', 'subscript', 'reason'): 1,
    ('modules/pipeline/worker.py', 'keyword', "'the pause budget cannot be read'"): 1,
    ('modules/pipeline/worker.py', 'keyword', "'waiting for its backoff'"): 1,
    ('modules/pipeline/worker.py', 'keyword', '_failed_reason_for_users(headline)'): 1,
    ('modules/pipeline/worker.py', 'keyword', '_failed_reason_for_users(stage.headline, reason)'): 1,
    ('modules/pipeline/worker.py', 'keyword', "f'{type(exc).__name__}: {exc}'"): 1,
    ('modules/pipeline/worker.py', 'keyword', 'reason'): 2,
    ('modules/pipeline/worker.py', 'keyword', 'result.reason'): 2,
    ('modules/pipeline/worker.py', 'keyword', 'result.reason if status is ProgressStatus.SKIPPED else None'): 1,
    ('modules/pipeline/worker.py', 'keyword', 'result.reason or SUPERSEDED'): 1,
    ('modules/transformers/graphdb.py', 'subscript', 'skip_reason'): 1,
    ('modules/transformers/sink_orchestrator.py', 'dict', 'GENERATED_SYMBOLS_ONLY'): 1,  # set with COMPLETED, so never shown as a wait
    ('query_main.py', 'dict', "f'{type(warmup_error).__name__}: {warmup_error}'"): 1,
    ('query_main.py', 'dict', 'health.reason'): 1,
    ('schema/arango/documents.py', 'dict', "{'type': ['string', 'null']}"): 2,
    ('services/artifact_registry/erasure.py', 'dict', 'DRAFT_DISCARDED_REASON'): 1,
    ('services/artifact_registry/registry.py', 'dict', 'DRAFT_DISCARDED_REASON'): 1,
    ('services/artifact_registry/registry.py', 'dict', 'reason'): 1,
    # a bump clears the reconcile marker, and so does its repair (complete_pending_version), whose own writes expect it
    # (the repair's, and the clear of a marker the artifact has moved past); the bump's guarded marker write expects the
    # reason the bump left (None) or read
    ('services/artifact_registry/versioning.py', 'dict', 'None'): 3,
    ('services/artifact_registry/versioning.py', 'dict', 'PENDING_RECONCILE_REASON'): 3,
    ('services/artifact_registry/versioning.py', 'dict', "record.get('reason')"): 1,
    ('services/docling/client.py', 'attribute', 'reason'): 1,
    ('services/docling/table_structure.py', 'attribute', 'reason'): 1,  # why the structure model's child could not start
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Agent not found or no permission'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Cannot reindex deleted record'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Folder not found'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Internal error: user record is malformed'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Knowledge base not found'"): 3,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Legacy KB record group missing _key/id'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'No permissions found to update'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'No users or teams provided'"): 2,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Only OWNER can update permissions'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Query execution failed'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Record group does not have a connector id or name'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', '"A file of a code repository cannot be reindexed on its own, because the repository\'s files form one code graph. Reindex the whole repository instead: a connector sync only picks up files that changed."'): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'User key not found'"): 2,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'Validation failed'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'You do not have access to this record group'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "'You do not have permission to access this knowledge base'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', 'FOLDER_CHANGED_DURING_DELETE_MESSAGE'): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "action_failed('check access to this record group')"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "cascade.get('reason') or f'Record {record_id} could not be deleted'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', 'f"The connector \'{display_name}\' is currently disabled. Enable it from Connector Settings and try again."'): 2,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Drive record deletion failed: {str(e)}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Gmail record deletion failed: {str(e)}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Insufficient Drive permissions. Role: {user_role}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Insufficient Gmail permissions. Role: {user_role}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Insufficient permissions. User role: {user_role}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Internal error: {str(e)}'"): 2,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Invalid role. Must be one of: {', '.join(valid_roles)}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'KB record deletion failed: {str(e)}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Knowledge base context not found for record {record_id}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Local FS record deletion failed: {str(e)}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Only mailbox owner can delete emails. Role: {user_role}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Only the connector owner can delete Local FS records. Role: {user_role}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Outlook record deletion failed: {str(e)}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Record group not found: {record_group_id}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Record not found: {record_id}'"): 5,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Transaction failed: {str(e)}'"): 4,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Unsupported connector: {connector_name}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'Unsupported record origin: {origin}'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'User not found: {user_id}'"): 8,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', "f'{node_var}.reason'"): 1,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', 'reason'): 2,
    ('services/graph_db/arango/arango_http_provider.py', 'dict', 'str(e)'): 10,
    ('services/graph_db/arango/arango_http_provider.py', 'subscript', 'reason'): 2,
    ('services/graph_db/arango/arango_http_provider.py', 'text', 'COLLECT recordType2 = recordType, indexingStatus2 = indexing'): 1,  # the stats read the stored reason to group byReason; writes nothing
    # The bind parameter of the statement that sets ``lastError`` and ``accessState`` 'unresolved' on rows of a custom source's ledger: a fixed
    # code, which the source's list of problems gives. Never a record's reason. PostgreSQL's twin names its column ``last_error`` and binds by position,
    # so the scan sees no writer there.
    ('services/graph_db/arango/ingest_rows.py', 'dict', 'reason'): 1,
    ('services/graph_db/common/utils.py', 'dict', 'reason'): 1,  # byReason's key in the stats reply, read from records; writes nothing
    ('services/graph_db/common/utils.py', 'dict', "'Not found, already deleted, or outside this connector'"): 1,
    ('services/graph_db/common/utils.py', 'dict', "f'Record not found: {record_id}'"): 1,
    ('services/graph_db/interface/graph_db_provider.py', 'dict', "'not supported by this backend'"): 1,
    ('services/graph_db/neo4j/ingest_rows.py', 'text', 'MATCH (n:<<ledger>>) WHERE n.id IN $ids AND <<owned>> SET n.'): 1,  # the same ledger write
    ('services/graph_db/neo4j/kh_scope.py', 'attribute', 'reason'): 1,
    ('services/graph_db/neo4j/kh_scope.py', 'dict', "'a sync is running'"): 1,
    ('services/graph_db/neo4j/kh_scope.py', 'dict', "'a sync started while stamping'"): 1,
    ('services/graph_db/neo4j/kh_scope.py', 'dict', "'listed by the full query'"): 1,
    ('services/graph_db/neo4j/kh_scope.py', 'dict', "'no such App'"): 1,
    ('services/graph_db/neo4j/kh_scope.py', 'dict', 'reason'): 1,
    ('services/graph_db/neo4j/kh_scope.py', 'subscript', "'a sync started while stamping; stays on the full query until the next stamp'"): 1,
    ('services/graph_db/neo4j/kh_scope.py', 'text', 'MATCH (m:KhScopeMeta {connectorId: $c}) WHERE m.generation ='): 2,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', 'CONNECTOR_OFF'): 2,
    ('services/graph_db/neo4j/neo4j_provider.py', 'text', ') WHERE n.id IN $ids AND n.indexingStatus = $off AND n.reaso'): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'text', 'WHERE n.connectorId = $connector AND n.indexingStatus = $off'): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Agent not found or no permission'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Cannot reindex deleted record'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Internal error: user record is malformed'"): 2,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Knowledge base not found'"): 5,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Legacy KB record group missing _key/id'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'No longer in this folder'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'No permissions found to update'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'No users or teams provided'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Only OWNER can update permissions'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Record group does not have a connector id or name'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', '"A file of a code repository cannot be reindexed on its own, because the repository\'s files form one code graph. Reindex the whole repository instead: a connector sync only picks up files that changed."'): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'User key not found'"): 2,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'User lacks permission to delete records'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'User lacks permission to delete this record'"): 1,  # the 403 answer of a refused delete, never a record's
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'Validation failed'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'You do not have access to this record group'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "'listing state not stamped yet'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "action_failed('check access to this record group')"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "cascade.get('reason') or f'Record {record_id} could not be deleted'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', 'f"The connector \'{display_name}\' is currently disabled. Enable it from Connector Settings and try again."'): 2,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'Internal error: {str(e)}'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'Invalid role. Must be one of: {', '.join(valid_roles)}'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'Knowledge base context not found for record {record_id}'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'Neo4j record deletion failed: {e}'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'Record group not found: {record_group_id}'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'Record not found: {record_id}'"): 5,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'The folder was not found in knowledge base {kb_label}. The folder may not exist or may belong to a different knowledge base.'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'Unsupported record origin: {origin}'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'User not found: {user_id}'"): 5,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "f'{node_var}.reason'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', "folder_in_trash(parent_folder.get('recordName'), 'upload files to it')"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', 'reason'): 3,
    ('services/graph_db/neo4j/neo4j_provider.py', 'dict', 'str(e)'): 12,
    ('services/graph_db/neo4j/neo4j_provider.py', 'keyword', "'split_cut_by_budget'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'keyword', "'split_undecided'"): 1,
    ('services/graph_db/neo4j/neo4j_provider.py', 'subscript', 'reason'): 2,
    ('services/graph_db/neo4j/neo4j_provider.py', 'text', 'SET n.indexingStatus = $to, n.reason = null'): 1,
    ('services/graph_db/postgres/delete.py', 'dict', "'User lacks permission to delete records'"): 1,
    ('services/graph_db/postgres/delete.py', 'dict', "'User lacks permission to delete this record'"): 1,
    ('services/graph_db/postgres/delete.py', 'dict', "cascade.get('reason') or f'Record {record_id} could not be deleted'"): 1,
    ('services/graph_db/postgres/delete.py', 'dict', "f'Knowledge base context not found for record {record_id}'"): 1,
    ('services/graph_db/postgres/delete.py', 'dict', "f'Record deletion failed: {e}'"): 1,
    ('services/graph_db/postgres/delete.py', 'dict', "f'Record not found: {record_id}'"): 1,
    ('services/graph_db/postgres/delete.py', 'dict', "f'User not found: {user_id}'"): 2,
    ('services/graph_db/postgres/hierarchy.py', 'dict', "'Validation failed'"): 1,
    ('services/graph_db/postgres/hierarchy.py', 'dict', 'None'): 1,
    ('services/graph_db/postgres/hierarchy.py', 'dict', 'str(e)'): 2,
    ('services/graph_db/postgres/kb.py', 'dict', "'Internal error: user record is malformed'"): 1,
    ('services/graph_db/postgres/kb.py', 'dict', "'Knowledge base not found'"): 2,
    ('services/graph_db/postgres/kb.py', 'dict', "'No users or teams provided'"): 1,
    ('services/graph_db/postgres/kb.py', 'dict', "f'Insufficient permissions on knowledge base {label}. OWNER or WRITER role required, but your role is: {role}.'"): 1,
    ('services/graph_db/postgres/kb.py', 'dict', "f'Invalid role. Must be one of: {', '.join(_ROLES)}'"): 1,
    ('services/graph_db/postgres/kb.py', 'dict', "f'The folder was not found in knowledge base {kb_label}. The folder may not exist or may belong to a different knowledge base.'"): 1,
    ('services/graph_db/postgres/kb.py', 'dict', "f'User not found: {user_id}'"): 1,
    ('services/graph_db/postgres/kb.py', 'dict', "folder_in_trash(parent.get('recordName'), 'upload files to it')"): 1,
    ('services/graph_db/postgres/kb.py', 'dict', 'str(e)'): 5,
    ('services/graph_db/postgres/kb_listings.py', 'dict', "'Knowledge base not found'"): 1,
    ('services/graph_db/postgres/kb_listings.py', 'dict', 'str(e)'): 1,
    ('services/graph_db/postgres/kg/hierarchy.py', 'attribute', 'reason'): 1,
    ('services/graph_db/postgres/kh_listing.py', 'dict', "d.get('reason')"): 1,
    ('services/graph_db/postgres/legacy_migrations.py', 'dict', "'Legacy KB record group missing _key/id'"): 1,
    ('services/graph_db/postgres/legacy_migrations.py', 'dict', 'str(e)'): 1,
    ('services/graph_db/postgres/records.py', 'dict', 'None'): 1,
    ('services/graph_db/postgres/sync_state.py', 'dict', 'reason'): 2,
    ('services/graph_db/postgres/sync_state.py', 'text', '/* pipeshub:graph.reset_indexing_status_for_connector */ UPD'): 1,
    ('services/graph_db/postgres/trash.py', 'dict', "'Cannot reindex deleted record'"): 1,
    ('services/graph_db/postgres/trash.py', 'dict', "'Record group does not have a connector id or name'"): 1,
    ('services/graph_db/postgres/trash.py', 'dict', '"A file of a code repository cannot be reindexed on its own, because the repository\'s files form one code graph. Reindex the whole repository instead: a connector sync only picks up files that changed."'): 1,
    ('services/graph_db/postgres/trash.py', 'dict', "'User key not found'"): 2,
    ('services/graph_db/postgres/trash.py', 'dict', "'You do not have access to this record group'"): 1,
    ('services/graph_db/postgres/trash.py', 'dict', "action_failed('check access to this record group')"): 1,
    ('services/graph_db/postgres/trash.py', 'dict', 'f"The connector \'{display_name}\' is currently disabled. Enable it from Connector Settings and try again."'): 2,
    ('services/graph_db/postgres/trash.py', 'dict', "f'Record group not found: {record_group_id}'"): 1,
    ('services/graph_db/postgres/trash.py', 'dict', "f'Record not found: {record_id}'"): 4,
    ('services/graph_db/postgres/trash.py', 'dict', "f'Unsupported record origin: {origin}'"): 1,
    ('services/graph_db/postgres/trash.py', 'dict', "f'User not found: {user_id}'"): 2,
    ('services/graph_db/postgres/trash.py', 'dict', 'str(e)'): 2,
    ('services/messaging/kafka/consumer/indexing_consumer.py', 'dict', "'attempts_exhausted'"): 1,
    ('services/messaging/kafka/consumer/indexing_consumer.py', 'dict', "'keep_failed'"): 2,  # a field of index.end, never a record's
    ('services/messaging/kafka/consumer/indexing_consumer.py', 'dict', "'no_retry_tracker'"): 1,
    ('services/messaging/kafka/consumer/indexing_consumer.py', 'dict', "'terminal'"): 1,
    ('services/messaging/kafka/handlers/entity.py', 'dict', 'CONNECTOR_OFF'): 1,
    ('services/messaging/kafka/handlers/entity.py', 'dict', 'None'): 2,  # clearing CONNECTOR_OFF: the turn-on re-queue, and its release under manual indexing
    ('services/messaging/kafka/handlers/entity.py', 'keyword', 'CONNECTOR_OFF'): 1,
    ('services/messaging/kafka/handlers/record.py', 'dict', "'nothing_to_rerun'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'dict', "'stage_rerun'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'dict', 'MEMBERSHIP_SYNC_PENDING'): 3,
    ('services/messaging/kafka/handlers/record.py', 'dict', 'prior_reason'): 1,
    ('services/messaging/kafka/handlers/record.py', 'dict', 'prior_reason if isinstance(prior_reason, str) and prior_reason else None'): 2,
    ('services/messaging/kafka/handlers/record.py', 'dict', 'reason'): 2,  # the second: `_note_outage_wait`, the waiting text of a still-QUEUED record
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'auto_index_off'"): 1,  # the run note of a queued event skipped after automatic indexing was turned off
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'symbols_only'"): 1,  # a vector rebuild's run note, never a record's
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'outage.reason'): 1,  # the queued reason of an outage hand-back (`retry_reason` stores it)
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'connector_inactive'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'connector_missing'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'fields_only'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'folder'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'in_trash'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'no_content'"): 1,  # the run note of an event whose record has no content, never a record's
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'no_stage_state'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'no_virtual_record_id'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'not_found'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'not_indexed'"): 1,  # chat content's dropped event; a log note, never a record's
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'org_deleted'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'parse_now_refused'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'queued_copies_release_failed'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'source_settling' if waits_for is not None else 'rate_limited'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'refresh_already_ran'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'replayed' if replayed else 'already_indexed'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'stage_moved'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'too_large'"): 2,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'too_large' if decision.refusal == 'too_large' else 'unsupported_type'"): 1,
    ('services/messaging/kafka/handlers/record.py', 'dict', 'CONNECTOR_OFF'): 1,  # a rebuild parks the record again: AUTO_INDEX_OFF, not a wait
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'CONNECTOR_OFF'): 2,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'CONNECTOR_REMOVED'): 1,  # the FAILED parse-now marker of a removed connector, never a queued reason
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'FIELDS_ONLY_NOTHING_TO_INDEX'): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'FOLDER_NOTHING_TO_INDEX'): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'RETRIES_EXHAUSTED'): 3,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'stored_reason'): 3,  # a terminal FAILED reason, never shown queued
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'file_too_large_to_read(extension)'): 1,
    # a stream 413: the record's AUTO_INDEX_OFF reason and the parse-now marker's FILE_TYPE_NOT_SUPPORTED reason; never shown queued
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'too_large'): 2,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'propagated_reason'): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'reason'): 5,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'skip_reason'): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', 'user_reason'): 1,
    ('services/messaging/kafka/handlers/record.py', 'subscript', 'reason'): 1,
    ('services/messaging/kafka/handlers/record.py', 'subscript', 'retry_reason(last_exception)'): 1,
    ('services/messaging/kafka/handlers/record.py', 'keyword', "'on_hold'"): 1,  # a log field of an event set aside while its work is on hold
    ('services/messaging/lease.py', 'attribute', 'reason'): 1,
    ('services/messaging/postgres/consumer.py', 'dict', "'claim_lost'"): 1,
    ('services/paid_calls/caps.py', 'dict', 'self.ocr.reason'): 1,  # a field of the plan's wire form, the OCR route's name for its choice; never a record's
    ('services/paid_calls/grant.py', 'attribute', 'reason'): 1,  # why a parse grant was rejected, in the error answer; never a record's
    ('services/paid_calls/interface.py', 'attribute', 'reason'): 1,  # why the endpoint refused a call, in the error answer; never a record's
    ('services/paid_calls/paths.py', 'dict', 'type(exc).__name__'): 1,  # the counter key of a record's path in the health answer; never a record's
    ('services/parsing/wait_reason.py', 'dict', 'None'): 3,
    ('services/parsing/wait_reason.py', 'dict', 'WAITING_FOR_PARSING_CAPACITY'): 2,
    ('services/permissions/errors.py', 'attribute', 'reason'): 1,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'connectors'"): 1,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'graph'"): 1,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'indexing'"): 2,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'indexingSettle'"): 1,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'noOrgNode'"): 1,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'orgActive'"): 1,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'projector'"): 1,  # the org erase's busy answer while the record-index projector quiesces; never a record's
    ('services/principal_lifecycle/org_purge.py', 'dict', "'residual'"): 1,
    ('services/principal_lifecycle/org_purge.py', 'dict', "'sourceFiles'"): 1,  # the org erase's busy answer while uploaded files are deleted; never a record's
    ('services/principal_lifecycle/org_purge.py', 'dict', "'storage'"): 1,  # the org erase's busy answer while storage still deletes a knowledge base's files; never a record's
    ('services/resource_governor/explain.py', 'dict', 'reason.value'): 1,
    ('services/resource_governor/controller.py', 'dict', "reasons.get(pool, 'static' if tick is None or not tick.active else 'start')"): 1,  # the capacity stats' reason for a pool's limit; never a record's
    ('services/resource_governor/explain.py', 'dict', 'brake_reason(reason).value if isinstance(reason, str) else None'): 1,  # the same explanation, for the index pools
    ('services/resource_governor/explain.py', 'dict', "widest['reason']"): 1,  # the same explanation, for the widest wait
    ('services/sandbox_alerts/event.py', 'dict', 'reason'): 1,
    ('services/vector_db/errors.py', 'attribute', 'reason'): 1,  # ExactSearchRefused: which exact-ranking refusal (too many, busy, unsupported); never a record's
    ('services/vector_db/opensearch/record_index.py', 'dict', "'mapping'"): 1,  # a log field: why the record index writer refused to start; never a record's
    ('services/vector_db/pgvector/pgvector.py', 'dict', "'not_connected'"): 1,  # a log field: why the store has no record index writer yet
    ('services/vector_db/pgvector/record_index.py', 'dict', "'schema_not_migrated'"): 1,  # a log field: why the record index writer refused to start
    ('services/vector_db/redis/redis_vector.py', 'dict', 'reason'): 1,  # a log field: why a search leg's reply was cut short (timeout, partial); never a record's
    ('sources/external/databricks/databricks.py', 'subscript', 'reason'): 1,
    ('sources/external/lumos/lumos.py', 'subscript', 'reason'): 1,
    ('sources/external/workday/workday.py', 'subscript', 'reason'): 1,
    ('utils/aimodels.py', 'attribute', 'reason if reason is not None else stt_refusal_reason(status_code)'): 1,
    ('utils/credential_refresh_log.py', 'dict', "'recursion'"): 1,
    ('utils/embedding_precision.py', 'dict', 'result.detail'): 1,
    ('utils/encryption/encryption_service.py', 'attribute', 'reason'): 1,  # SecretUnavailable's code (decrypt_failed, ...); never a record's
    ('utils/indexing_timing.py', 'dict', 'reason'): 1,
    ('utils/spool.py', 'dict', "st.disabled_reason or 'not started'"): 1,
    ('web/errors.py', 'attribute', 'reason'): 1,
}

# The writers that can leave a text the UI shows on a queued or in-progress record.
SHOWN = {
    "services/parsing/wait_reason.py",
    "services/messaging/kafka/handlers/record.py",  # `retry_reason`: the queued reason of a hand-back
    "modules/indexing/rate_limit_deferral.py",  # `rate_limited_will_retry`, matched by its wording
}


def _field(part: ast.FormattedValue) -> str:
    conversion = f"!{chr(part.conversion)}" if part.conversion != -1 else ""
    spec = f":{ast.unparse(part.format_spec)[2:-1]}" if part.format_spec is not None else ""
    return f"{{{ast.unparse(part.value)}{conversion}{spec}}}"


class _FStrings(ast.NodeTransformer):
    """Writes every f-string in one fixed quoting style.

    ``ast.unparse`` quotes an f-string that has quotes inside its braces differently from one Python patch release to the
    next (``f'a {', '.join(x)}'`` on one, ``f"a {', '.join(x)}"`` on another), so a key built from its output would only match
    on the interpreter that wrote it. The tree is the same on all of them, so the text is built from the tree here: literal
    parts as they are, each expression through ``ast.unparse``, in single quotes (double ones if a literal part has a single).
    """

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        self.generic_visit(node)
        body = "".join(
            part.value.replace("{", "{{").replace("}", "}}") if isinstance(part, ast.Constant) else _field(part)
            for part in node.values
            if isinstance(part, (ast.Constant, ast.FormattedValue))
        )
        quote = '"' if "'" in "".join(p.value for p in node.values if isinstance(p, ast.Constant)) else "'"
        return ast.copy_location(ast.Name(id=f"f{quote}{body}{quote}", ctx=ast.Load()), node)


def _text(node: ast.AST) -> str:
    """``ast.unparse`` of the node, the same on every Python 3.12 patch release."""
    text = ast.unparse(node)
    if "f'" not in text and 'f"' not in text:
        return text
    # Rebuilt from the text, not copied from the tree: a deep copy follows every attribute another tool hung on a node (a
    # parent link reaches the whole file), which ran past the timeout in CI.
    return ast.unparse(_FStrings().visit(ast.parse(text, mode="eval")))


def scan() -> Counter[tuple[str, str, str]]:
    found: Counter[tuple[str, str, str]] = Counter()
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        if rel.startswith(NOT_RECORDS):
            continue
        text = path.read_text()
        if "reason" in text:  # every form of writer names it, so a file without the word is not parsed
            found.update(_forms(text, rel))
    return found


def _forms(source: str, rel: str) -> Counter[tuple[str, str, str]]:
    found: Counter[tuple[str, str, str]] = Counter()
    tree = ast.parse(source)
    names = {
        t.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and n.value.value == "reason"
        for t in n.targets
        if isinstance(t, ast.Name)
    }

    def is_reason(key: ast.AST | None) -> bool:
        return (isinstance(key, ast.Constant) and key.value == "reason") or (isinstance(key, ast.Name) and key.id in names)

    about_status = "indexingStatus" in source or "indexing_status" in source
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if is_reason(key):
                    found[(rel, "dict", _text(value))] += 1
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and is_reason(target.slice):
                    found[(rel, "subscript", _text(node.value))] += 1
                elif isinstance(target, ast.Attribute) and target.attr == "reason":
                    found[(rel, "attribute", _text(node.value))] += 1
        elif isinstance(node, ast.Call):
            if about_status or _STATUS_CALL.search(ast.unparse(node.func)):
                for kw in node.keywords:
                    if kw.arg == "reason":
                        found[(rel, "keyword", _text(kw.value))] += 1
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) > 20
            and _QUERY_WRITE.search(node.value) and _QUERY_VERB.search(node.value)
        ):
            found[(rel, "text", " ".join(node.value.split())[:60])] += 1
    return +found


def _marker(file: str, pattern: str) -> str:
    match = re.search(pattern, (FRONTEND / file).read_text())
    assert match, f"{file} no longer has its marker"
    return match.group(1)


def _wait_marker() -> str:
    return _marker("wait-reason.ts", r"WAIT_REASON_PREFIX\s*=\s*'([^']+)'")


def _rate_limit_marker() -> str:
    return _marker("rate-limit-pause.ts", r"RATE_LIMIT_PAUSE_WORDING\s*=\s*'([^']+)'")


# One pass parses the whole tree: more than the default 60 s on a loaded runner.
@pytest.mark.timeout(180)
def test_inventory() -> None:
    allowed = Counter(WRITERS)
    for file, form, value, count in edition.extra_reason_writers():
        allowed[(file, form, value)] += count
    unknown = {key: n for key, n in scan().items() if n > allowed.get(key, 0)}
    assert not unknown, (
        "a reason is written here and the UI's handling of it is not decided; add it to WRITERS (and to SHOWN if the UI "
        f"shows it while the record is queued or in progress): {sorted(unknown.items())}"
    )


def test_every_writer_form_is_found() -> None:
    """Each form of writer is seen by the scan, so the inventory cannot miss one."""
    sources = {
        "dict": 'x = {"a": 1, "reason": "t"}',
        "dict_name": '_K = "reason"\ny = {_K: "t"}',
        "subscript": 'u["reason"] = "t"',
        "attribute": "rec.reason = 't'",
        "keyword": 'doc.update(reason="t")',
        "keyword_dict": 'dict(indexingStatus="QUEUED", reason="t")',
        "text": "q = \"UPDATE r WITH {indexingStatus: 'QUEUED', reason: 'a long wait text'} IN records\"",
    }
    for form, source in sources.items():
        found = _forms(source, "x.py")
        assert found, form
        assert sum(found.values()) >= 1, form
    assert not _forms('log("reason")\nz = {"other": 1}\nf(note="t")', "x.py")


def test_an_f_string_key_does_not_depend_on_the_python_patch_release() -> None:
    """The key of a writer with quotes inside an f-string's braces is one fixed text (``ast.unparse`` varies by release)."""
    (key,) = _forms("x = {'reason': f\"Invalid role: {', '.join(roles)}\"}", "x.py")
    assert key == ("x.py", "dict", "f'Invalid role: {', '.join(roles)}'")
    (key,) = _forms("x = {'reason': f\"It's {name}\"}", "x.py")
    assert key == ("x.py", "dict", 'f"It\'s {name}"')


def test_a_changed_value_is_a_different_writer() -> None:
    before = _forms('u["reason"] = ORG_DELETED_REASON', "x.py")
    after = _forms('u["reason"] = WAITING_FOR_PARSING_CAPACITY', "x.py")
    assert set(before) != set(after)


def test_the_scan_covers_the_whole_tree() -> None:
    assert "services/messaging/redis_streams/indexing_consumer.py" not in NOT_RECORDS
    scanned = {p.relative_to(APP).as_posix() for p in APP.rglob("*.py") if not p.relative_to(APP).as_posix().startswith(NOT_RECORDS)}
    assert "services/messaging/redis_streams/indexing_consumer.py" in scanned
    assert "services/graph_db/arango/arango_http_provider.py" in scanned
    assert "connectors/sources/github_teams/repos.py" in scanned  # a connector writes its records' reason


def test_the_texts_match_what_the_ui_shows() -> None:
    wait, pause = _wait_marker(), _rate_limit_marker()
    waiting = user_errors.WAITING_FOR_PARSING_CAPACITY
    assert waiting.startswith(wait)
    for name, text in vars(user_errors).items():
        if isinstance(text, str) and name.isupper() and name != "WAITING_FOR_PARSING_CAPACITY":
            assert not text.startswith(wait), name
            assert pause not in text, name
    paused = user_errors.rate_limited_will_retry("Source", 2_000_000, 1_000_000)
    assert pause in paused
    assert not paused.startswith(wait)
    assert SHOWN <= {file for file, _, _ in WRITERS}


def test_a_new_waiting_text_has_to_be_listed() -> None:
    candidates = {
        name for name, value in vars(user_errors).items()
        if isinstance(value, str) and name.isupper() and re.search(r"(WAIT|RETRY|REQUEUE|QUEUED)", name)
    }
    assert candidates <= {
        "WAITING_FOR_PARSING_CAPACITY", "WAITING_FOR_AI_SETTINGS", "RETRY_SCHEDULED", "PARSE_WORKER_KILLED_RETRYING", "RECOVERY_REQUEUED", "RECOVERY_RETRY",
    }, sorted(candidates)
