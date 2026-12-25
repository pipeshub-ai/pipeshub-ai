# Connectors service API — agent guide

This folder is the HTTP API of the connectors service (`:8088`): connector create, read, config, toggle and delete, the OAuth sign-in and its callback, OAuth apps, record streaming and reindex. Read this before you change a route or helper here. Repo-wide rules are in the root [AGENTS.md](../../../../../AGENTS.md), above all "Logging and errors". Building or changing a connector **source** is a different job: read [CONNECTOR.md](../../../../../CONNECTOR.md) and [docs/connectors/](../../../../../docs/connectors/).

## How it fits

```mermaid
flowchart LR
  UI["Frontend"] --> Node["Node API<br/>modules/tokens_manager and other proxies"]
  Node -->|"4xx detail shown to the user<br/>5xx replaced"| API["connectors/api<br/>router.py and friends"]
  API --> Reg["ConnectorRegistry<br/>(app.state.connector_registry)"]
  API --> KV[("KV via ConfigurationService<br/>/services/connectors/{id}/config<br/>OAuth apps per connector type")]
  API --> Graph[("IGraphDBProvider")]
  API --> Prov["OAuthProvider<br/>token exchange"]
```

Node forwards the request and passes a 4xx `detail` through word for word ([backend/nodejs/apps/src/modules/AGENTS.md](../../../../nodejs/apps/src/modules/AGENTS.md), [backend/nodejs/apps/src/libs/AGENTS.md](../../../../nodejs/apps/src/libs/AGENTS.md)).

## Files

| File | What it does |
| --- | --- |
| `router.py` | Almost every route of the service (about 11,000 lines; map below) |
| `user_access_router.py` | Per-user access: a user connects their own account to a team connector. `complete_user_sign_in` finishes that OAuth sign-in when the shared callback sees its state marker |
| `artifacts_router.py` | The artifact gallery routes |
| `permission_explain_router.py` | Why one person can or cannot read one record (admins only) |
| `linked_items.py` | Takes the linked items a reader cannot open out of a record's blocks, with their names |
| `connector_resolvers.py` | `resolve_config_service`, `resolve_oauth_config(s)`, OAuth app masking and inheritance. The router imports them through `app.edition_config` |
| `connector_stats_cache.py` | Shares the `GET /api/v1/stats` count per (org, connector) for a short TTL |
| `../core/base/token_service/oauth_service.py` | `read_oauth_config`, `OAuthStoreUnavailableError`, `OAuthStateError`, `OAuthProvider` |
| `../../utils/user_messages.py` | Client-safe `detail` text: `action_failed`, `not_found`, `provider_failure`, `DATABASE_UNREACHABLE` |

### Finding your way in `router.py`

Sections are marked with `# ====` banner comments; `grep -n '^@router\.' router.py` lists every route. In file order:

1. **Record content and streaming**: `get_record_content_internal`, `get_signed_url`, `stream_record_internal`, `download_file`, `stream_record`, `get_record_stream` (convert to PDF).
2. **Records, knowledge graph, reindex**: `get_record_by_id`, `get_record_content`, `knowledge_graph_navigate`, `knowledge_graph_lookup`, `delete_record`, `reindex_single_record`, `get_connector_stats_endpoint`, `reindex_record_group`, `cleanup_vector_store`, `reindex_vector_store`, `reindex_connector`.
3. **Shared checks and helpers**: `get_validated_connector_instance`, `require_connector_not_locked` (and its record and record-group variants), config trimming and secret masking (`_config_for_response`, `_without_masked_secrets`), `check_beta_connector_access`, `_encode_state_with_instance` / `_decode_state_with_instance`, `_get_config_path_for_instance`.
4. **Registry & Instance Endpoints**: `get_connector_registry`, `get_all_scheduled_connector_instances_internal`, `get_connector_instances` and the active, inactive and configured lists.
5. **Instance Configuration Endpoints**: OAuth app writes (`_handle_oauth_config_creation`, `_full_save_oauth_app`, `_undo_oauth_app_write`), the create rollback (`_CreateUndo`, `_create_failure_detail`), `create_connector_instance`, `get_connector_instance`, `get_connector_instance_config`, `stop_connector_sync`, `update_connector_instance_auth_config`, `update_connector_instance_filters_sync_config`, `update_connector_instance_config`, `update_connector_instance_name`.
6. **Common Helper Functions**: `_get_user_context`, `_validate_admin_only`, `_validate_connector_permissions`, `_check_oauth_name_conflict`.
7. **OAuth Endpoints**: `_build_oauth_flow_config`, `get_oauth_authorization_url`, `handle_oauth_callback`.
8. **Filter Endpoints**: `get_connector_instance_filters`, `get_filter_field_options`, `save_connector_instance_filters` (deprecated).
9. **Connector Toggle Endpoint**: `_build_and_store_connector`, `_revert_toggle`, `toggle_connector_instance`, then `delete_connector_instance`.
10. **Schema Endpoint**: `get_connector_schema`, `check_connector_connection`, `get_connector_egress_ips`, `get_active_agent_instances`.
11. **OAuth Config Management Endpoints** (`/api/v1/oauth/...`, the OAuth apps): registry reads, `create_oauth_config`, `list_oauth_configs`, `get_oauth_config_by_id`, `update_oauth_config`, `delete_oauth_config`, with `_create_or_update_oauth_config` and `_get_oauth_configs_from_etcd`.
12. **Permissions**: `get_permission_status`, `set_permission_filter`.

## Rules

- **A record's content names only the linked items its reader can open.** Every connector answer for a person or an agent leaves through `_serve_record_bytes`, which passes it to `with_openable_links` with the check of `_openable_by_caller`: the user's access, less what a connected app's limit leaves out. A row of a Notion table is shown only to a reader of the row's own page: its first link, when that record's `externalRecordId` is the row's `page_id`. When a check cannot answer, the route answers 503, never shorter content. `every_link=True` skips it and is for the indexing service alone. `get_record_content_internal` reads the limit of the app behind an agent's run from the token's `readerLimit` (`bind_reader_limit`). A new caller has to choose `open_ids`. Pinned by `test_linked_items_in_content.py` and `test_record_content_links_route.py`.
- **Read a connector's config or OAuth apps so that an outage raises.** Use `read_oauth_config(config_service, path)` for a connector's config and `get_config(path, default=[], raise_on_error=True)` for an OAuth app list. A plain `get_config` answers its default when the store does not answer, and a write built on that empty answer wiped saved settings and apps. `read_oauth_config` raises `OAuthStoreUnavailableError`; a value that is there but cannot be decrypted still reads as unset, since a retry cannot fix it. Pinned by `tests/unit/connectors/api/test_router_config_read_outage.py` and `tests/unit/connectors/test_oauth_config_read_outage.py`. The general rule is the root's "An outage is not an absence".
- **The OAuth callback answers a failure in its body, so it must mark it.** `handle_oauth_callback` returns `success: False` with a `redirect_url`, not an error status. Every failure branch calls `mark_request_failure(request, ..., error_class=..., reason=...)`; the token exchange's failure goes with `include_error_text=False`, because its text quotes the token URL and the provider's answer. The fields and classes are in [docs/logging.md, "Tool calls and MCP (Python)"](../../../../../docs/logging.md#tool-calls-and-mcp-python). Pinned by `test_oauth_callback_logging.py`.
- **A refused callback or our own store failure never signs the connector out.** Only a failure after the caller passed the permission checks (`authorized_connector_id` is set) that is neither `OAuthStateError` (stale, replayed or claimed code) nor `OAuthStoreUnavailableError` sets `isAuthenticated` to false. The connector id is bound to the log line only after those checks. A state that does not decode to a string `state` and `connector_id` is `bad_request`, `reason=invalid_state`. Pinned by `test_oauth_callback_store.py` and `test_oauth_callback_logging.py`.
- **Connector create is a multi-step write that takes itself back.** After the instance write, `create_connector_instance` records each later write on its `_CreateUndo` before making it. On any failure `_CreateUndo.run` deletes the config, then the instance, and stops at the first step it cannot undo, leaving the instance for the admin to finish or delete. `_created_but_not_saved` answers a connector still there, marked `retry_safe = False` so an outage behind it stays a 500 (a 503 tells the client to send the create again, which answers "name already used"); `_create_failure_detail` names an OAuth app that was or may have been saved. OAuth apps are never put back: a new one may already be linked by another connector, and putting an updated one back would be a blind write over a concurrent edit (the undo does not use `compare_and_set_config`). Pinned by `test_router_create_rollback.py`; on real stores by `tests/integration/graph_db/test_connector_create_discard_real_backends.py` and `tests/integration/graph_db/postgres/test_connector_create_discard.py`.
- **An OAuth app's sign-in destinations are https-only, checked as it is saved.** Every app is saved through `_update_oauth_infrastructure_fields`, after the fields sent are merged into the stored ones: it checks the app's `config` URLs and the top-level `authorizeUrl` / `tokenUrl` the sign-in flow reads (`validate_oauth_destinations`; the registry's own default is code, not a stored value, so it is not checked) and answers 400 for an http one, leaving the stored and cached apps as they were (each route edits a copy of what it read). `update_oauth_config` copies an explicitly sent `config.authorizeUrl` / `config.tokenUrl` to the top-level field before that check, so an edit that sends an https replacement repairs an app stored with an http one, while an edit that omits it keeps the stored http URL and is still refused. A blank `config.authorizeUrl` / `config.tokenUrl` is not a new value: it neither clears nor replaces the top-level field, which stays as stored and is still checked. Pinned by `test_oauth_destination_validation.py`.
- **A save that did not land fails the request.** Routes write with `set_config(..., raise_on_error=True)` and the registry's `update_connector_instance` / `create_connector_instance_on_configuration(..., raise_on_error=True)`, so a store outage reaches the catch-all as the cause of its 500 and the request layer answers 503 (an `await_or_503` there would be caught by create's take-back and lose its "may have been saved" detail). One exception keeps the 500: a `PUT /config` that signs the connector out or tried to write an OAuth app answers any 5xx, an outage's 503 `HTTPException` included, as its own 500 marked `retry_safe = False` (the new credentials may be stored, so a retry would skip the sign-out). An instance write that raised may have committed, so the registry reads the node back and discards it before raising; when that read or discard fails, create answers `_created_but_not_saved`. Only a write that provably never left (every attempt refused its connection: a driver that retried keeps the earlier attempts in the exception's context, so every exception in its causes and contexts must be a `ConnectionRefusedError` or name its own cause, and a retry that failed unchained is read back; PostgreSQL's `ConnectionLost.retry_safe`) skips the check and keeps its 503. A store that answers `False` without raising is a refusal, and each caller answers it: `_create_or_update_oauth_config` logs it and returns `None`, which `_handle_oauth_config_creation` answers with a 500; create's own config write raises `OAuthStoreUnavailableError` into its take-back; the config, auth-config and filters-sync saves raise their own 500. A save that changes what is synced (filters-sync, or `PUT /config` with filters) writes `pendingFullSync` before its config (`_owe_full_sync`), so a retry after a failed write still sees the change, and again in its instance update after the config: an enable racing the save can start a sync that clears the flag and reads the old filters, and the second write keeps a full sync owed. With `raise_on_error=True` the registry's instance write answers None only for an instance that is gone or no longer the caller's, so each save, rename and toggle answers that with 404 `not_found("This connector")`, not a 500; the retry-unsafe `PUT /config` passes it through. Never report a connector or app as saved when it was not. Pinned by `test_router_create_oauth_app_save.py` and `test_router_store_write_outage.py`.
- **A 4xx `detail` is written for the user.** Node shows it as is (root rule). Use the helpers in `app/utils/user_messages.py`, map registry `ValueError`s through `_setup_failure_message`, and pass `str(e)` only for an exception whose text was written for the reader, on a line ending `# user-written message`. `tests/unit/utils/test_no_raw_exceptions_in_api_errors.py` holds `router.py` at zero raw exception details.
- **A source failure on a route that reads no item answers what a stream would.** Starting a connector (`_build_and_store_connector`, behind toggle on, cold filter options and cold streams) and `get_filter_field_options` pass a failure of the source call through `connection_failure` (`core/base/error/stream_errors.py`): a reconnect 409, 403, 429 with `Retry-After`, 502 or 504; a `ConnectorInitError` keeps its words, with the outage's status when it was raised `from` one (`outage_status_for`). On the indexer's route (`stream_record_internal`) a start-up 403 answers 409: the indexer fails a 403 for good but retries a 409, and a connector that cannot start refuses every record, not one. The failure line is classed as answered (`_log_mapped_failure`: a rate-limited 403 answered 429 is `rate_limited`). Wrap only the calls to the source, never the route's outer `except`: a store `ConnectionError` there would read as "Could not reach {source}". Pinned by `test_router_vendor_errors.py`.
- **Read a hand-parsed body with `app/api/request_body.py`.** `read_json_object(request)` answers 400 for a body that is not JSON, not an object or cut off by the client leaving (`required=False` reads an empty body as `{}`, as reindex does), and `text_field(body, key)` answers 422 for a text field of another type. A body used unchecked crashed into the route's catch-all, so a client's mistake answered 500. Pinned by `test_router_body_errors.py`.
- **Every route declares who may call it.** Put `Depends(require_scopes(OAuthScopes...))` (or a service-token dependency) on the decorator, and add `Depends(require_connector_not_locked)` to a write on a connector, which answers 409 while the connector is locked or being deleted (`_check_connector_not_deleting`; toggle, which has no route dependency, checks it before its "already in that state" answer). Pinned by `test_router_toggle_while_deleting.py`; the route's OpenAPI operation lists that 409 (`test_locked_routes_document_409.py`). `tests/unit/api/test_route_auth_policy.py` fails for a route with no auth policy and lists every route that admits a service token.
- **A token's knowledge limit applies to every connector route.** A route that takes a `connector_id` (path or query) declares `Depends(keep_connector_inside_connection)` before any dependency that reads the connector, so a connector the limit does not name answers the 404 of a made-up id; a route that finds the id in its body or state asks `keep_connector_inside_connection` or `connector_outside_connection` itself. A paged list reads through `connector_page_inside_connection`, so its totals match, an unpaged one passes its rows through `connectors_inside_connection`, and a job over every connector declares `Depends(refuse_any_connection_limit)`. A route that creates a connector or a collection declares `Depends(refuse_new_source_with_connection_limit)`. A dependency does not run when a route's function is called as a plain function (as `app/api/routes/local_repos.py` does): that caller applies the limit itself. A limit that names only folders in a connector does not reach the connector. An agent's knowledge follows the limit through `app/api/agent_knowledge_limit.py`: a source outside it is shown by its id, cannot be attached, and is never dropped or changed by a save. Pinned by `test_connector_routes_knowledge_limit.py` and `test_agent_knowledge_token_limit.py`.
- **Get the config service and OAuth apps through the resolvers.** Use `resolve_config_service(container, org_id)`, `resolve_oauth_config` and `resolve_oauth_configs`, imported from `app.edition_config` as the router does, not a config service or app list built by hand.
- **Stored files are relayed in chunks, never read whole.** `stream_record_internal` and the artifact stream use `relay_stored_file` (`app/utils/api_call.py`): a capped type (`.log`, `.cfg`) is checked against `Content-Length` before the first byte (413), and a relay that ends short of its length raises inside the stream so the client sees a payload error and retries. Do not put `make_api_call(...)` and `Response(content=buffer)` back on a storage buffer route. Pinned by `tests/unit/connectors/api/test_stream_record_relays.py`.
- **Pin and include entries are looked up, written canonical, and refused in a fixed order.** `update_connector_instance_filters_sync_config` and `update_connector_instance_config` (the routes that save sync filters) call `_validate_sync_filter_selections(..., new_folder_rules=True)` and then `_canonicalise_code_entries`, in that order. Validation first: it answers 400 for an entry that does not parse (`entry_problems`), for a second pin of one repository, for any operator but `in` on Pinned Revisions or Include Paths (the sync reads only the values, so "not in" would act as its opposite), and, on a connector type that does not declare both filters, for an entry that needs a lookup (`entries_awaiting_lookup`: creation has no signed-in source to look up in, so creation refuses these entries). Only then does `_canonicalise_code_entries` look up the repositories, branches and tags (`canonicalise_entries`, 400 naming the entry when one is missing) and write the entries as `owner/repo#<id>@<revision>[~<qualified ref>]` and `owner/repo#<id>:<spec>`; it does nothing, and builds no connector, unless an entry is new or changed. A tag pin (`owner/repo@v1`) is not looked up at save: only the repository is, so a missing tag is saved and the sync refuses it, keeping the records; an explicit `~ref` is resolved at save and a missing one is a 400. Entries already stored are not judged again on a later save. A save that changes only the branch or the pins keeps the checkpoints (`code_filters_need_full_sync`). Pinned by `test_router_filters_resync_and_admission.py` and `tests/unit/connectors/core/test_code_repo_entries.py`.
- **Logging** follows [docs/logging.md](../../../../../docs/logging.md): the request line in "HTTP requests (Python)" (including `connector.route.failed op=rollback`), token refresh in "Credential refresh", and sync runs in "Connector sync runs".

## Decisions

- **An OAuth config read that fails raises instead of answering empty** (#6278). Reading the default on a timeout made a list or config write built on it wipe saved connector settings and OAuth apps.
- **A stale or refused callback leaves the connector as it was** (#6235, #6254). The callback used to clear `isAuthenticated` on any failure, so a replayed or second callback signed out a working connector, and a store outage lost a sign-in that had succeeded.
- **The client's bad callback is `bad_request`, not our error** (#6286, #6328). A stale code or a wrong-shape state is the request's fault, so it logs at WARNING, not ERROR.
- **Create takes back what it wrote, newest first, but not OAuth apps** (#6331). Leaving a half-created instance kept its name taken, so a retry failed with "name already used". Restoring an updated app could overwrite a concurrent edit, since the restore would be a blind write (the store had no compare-and-set then; `compare_and_set_config` came later, in #5877), so the failure detail names the app instead.
- **A failed app or settings save fails the create** (#6285). The create used to answer success with the settings missing.

## Changing this code

### Adding a route

- Put it in the matching section of `router.py`, or in its own router file for a separate feature (as `user_access_router.py` is), mounted in `connectors_main.py`. A new router file also goes in `_ROUTERS` in `tests/unit/api/test_route_auth_policy.py`.
- Declare its auth dependency, and `require_connector_not_locked` for a connector write.
- Read the stores so an outage raises and answers 503 (`get_*_or_503` in `app/utils/user_lookup.py` for graph reads).
- Write every 4xx `detail` for the user.
- Keep `backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml` in sync, and add the Node proxy route.

### Editing a write path (create, config, auth, OAuth apps)

- Read what you merge into with `read_oauth_config` or `raise_on_error=True`.
- Deep-copy a config before changing it: the config service may hand out its cached object (see `update_connector_instance_auth_config`).
- In `create_connector_instance`, record a new write on `_CreateUndo` before making it, and extend `_create_failure_detail` when the user needs to know what was left.
- Add a case where the store fails part way, not only the happy path.

### Editing the OAuth callback

- Keep the order: decode the state, check the caller, then bind `connector_id` and set `authorized_connector_id`.
- Give a new failure branch its own `reason` and `error_class` through `mark_request_failure`, and decide whether it may sign the connector out.

### Removing a route

- Remove it from the OpenAPI file and the Node proxy in the same PR, and drop it from `_SERVICE_TOKEN_ROUTES` in `test_route_auth_policy.py` if it is listed there.

## Tests

From `backend/python`:

```bash
pytest tests/unit/connectors/api/
pytest tests/unit/connectors/test_oauth_config_read_outage.py tests/unit/connectors/test_oauth_service.py
pytest tests/unit/api/test_route_auth_policy.py tests/unit/utils/test_no_raw_exceptions_in_api_errors.py
pytest tests/permissions -m "not integration"
```

- Rules above: `test_router_config_read_outage.py`, `test_oauth_callback_store.py`, `test_oauth_callback_logging.py`, `test_router_create_rollback.py`, `test_router_create_oauth_app_save.py` (all in `tests/unit/connectors/api/`).
- The create rollback on real graph stores: `tests/integration/graph_db/test_connector_create_discard_real_backends.py` and `postgres/test_connector_create_discard.py` (need running services).
- `tests/permissions` is the `oracle` job of `.github/workflows/permission-conformance.yml`, which runs on any PR that touches `backend/python/app/**`. `test_matrix_coverage.py` pins connector source code by function and anchor text (`matrix.CONNECTORS`, `matrix.ANCHORS`), so moving or renaming code under `app/connectors/sources/` fails it until the evidence is updated.

## Keeping this file true

When you change a rule, a decision, a file or symbol named here, or the order of sections in `router.py`, update this file in the same PR. Cite files and symbols, not line numbers.
