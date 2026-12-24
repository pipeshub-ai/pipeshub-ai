# Graph store (`services/graph_db`) — agent guide

This folder is the knowledge graph behind `IGraphDBProvider`, with one provider each for Neo4j, ArangoDB and PostgreSQL. Read it before you add or change a provider method, call the graph from a background job, boot step or scan, or handle a failed graph read. The rule that a graph change covers all three stores, and `NotImplementedInPostgres`, are in the root [AGENTS.md](../../../../../AGENTS.md) ("Storage is pluggable"). Org binding is in [docs/org-context.md](../../../../../docs/org-context.md), and provider logging in [docs/logging.md](../../../../../docs/logging.md), "Database queries (Python)".

## How it fits

`GraphDBProviderFactory.create_provider` reads `DATA_STORE` and builds one provider for the process. It wraps that provider in `announce_store_calls`, which announces how long each call took. Callers only see `IGraphDBProvider`.

```mermaid
flowchart LR
  Caller["Feature code<br/>(IGraphDBProvider)"] --> Factory["GraphDBProviderFactory<br/>DATA_STORE"]
  Factory -->|neo4j| N["Neo4jProvider<br/>neo4j/neo4j_provider.py"] --> NC["Neo4jClient<br/>(Cypher)"]
  Factory -->|arangodb| A["ArangoHTTPProvider<br/>arango/arango_http_provider.py"] --> AC["ArangoHTTPClient<br/>(AQL over HTTP)"]
  Factory -->|postgres| P["PostgresGraphProvider<br/>postgres/provider.py (mixins)"] --> PB["PgBase._q"] --> K["KernelDB (app/core/db)<br/>row-level security on the bound org"]
```

How a query reaches each store:

- **Neo4j.** A `Neo4jProvider` method builds Cypher and runs it through `Neo4jClient` (`neo4j/neo4j_client.py`). The client writes `db.query.failed` and `db.query.slow`.
- **ArangoDB.** An `ArangoHTTPProvider` method builds AQL and sends it through `ArangoHTTPClient` (`arango/arango_http_client.py`), which logs the same way.
- **PostgreSQL.** `PostgresGraphProvider` is one mixin per group of methods (`postgres/identity.py`, `records.py`, `permissions.py`, `core.py`, and so on). Nodes are rows of `graph.nodes` and edges are rows of `graph.edges`. Every statement goes through `PgBase._q` into `KernelDB.run` (`app/core/db/uow.py`), which opens a unit of work for the bound org. An interface method that no mixin defines is stubbed to raise `NotImplementedInPostgres`, and `unimplemented()` lists the stubs. `postgres/kg/` projects `graph.*` into the typed `kg` tables the listings read. The schema and the vetted SQL functions live in `backend/db/versions/graph/`.
- **Org check.** `IGraphDBProvider.__init_subclass__` wraps every `org_id` argument with `instrument_org_methods`, which runs the shadow and enforce check from [docs/org-context.md](../../../../../docs/org-context.md).
- **Write capture.** `__init_subclass__` also routes every public coroutine method of a provider that `captures_writes` (Neo4j and ArangoDB, mixins' methods included; not PostgreSQL) through `capture/runtime.py`, between the record-group stamp and the org check, so the org check runs first. An inherited method is wrapped on the class that defines it, so `vars(cls)` still lists only a class's own overrides; a class PostgreSQL shares carries the wrapper too, which stays a pass-through while no switch is configured, and PostgreSQL classes carry no capture specs. It is for copying a running install's graph into PostgreSQL. While capture is off a call costs one attribute read; the first call of a process reads the switch, and none is read while no switch is configured. Nothing arms until `REGISTRY_COMPLETE` is set (see "Arming" below). The three wraps share `app/utils/wrap_coroutines.py`.

## Files

| File | What it does |
| --- | --- |
| `interface/graph_db_provider.py` | `IGraphDBProvider`: every graph operation, its contract, and shared defaults |
| `graph_db_provider_factory.py` | `GraphDBProviderFactory`: picks the provider from `DATA_STORE` |
| `neo4j/neo4j_provider.py`, `neo4j/neo4j_client.py` | The Neo4j provider and its driver client |
| `arango/arango_http_provider.py`, `arango/arango_http_client.py` | The ArangoDB provider and its HTTP client |
| `postgres/provider.py` | Composes the PostgreSQL mixins, stubs the rest (`unimplemented()`) |
| `postgres/base.py` | `PgBase`: `_q`, `_system_read`, explicit transactions (`_Txn`), `NotImplementedInPostgres` |
| `interface/graph_import.py`, `postgres/graph_import.py` | `GraphImportTarget`: whole documents copied from another graph store, kept as the source holds them (insert-only fields, trash state, removed fields). It derives nothing: a field kept in step across collections, such as the code files' scope, comes with the copied documents of each. Not on `IGraphDBProvider`; only the PostgreSQL provider implements it, and only `app/migrations/graph_to_pg/` calls it (`tests/unit/services/graph_db/test_graph_import_target.py`) |
| `postgres/kg/registry.py` | Every PostgreSQL method that writes `graph.nodes` or `graph.edges`, and whether it changes `kg` |
| `memory_collections.py` | Memory's own graph collections (`memoryItems`, memory v2), kept out of `CollectionNames` |
| `common/` | Helpers shared by the providers (record visibility, name matching, cascade retry) |
| `capture/` | The graph write capture: its two ports (`ports.py`: `GraphCapture`, `ChangeFeed`), the per-process runtime and the wrapper on every provider method (`runtime.py`), and what holds the copy's floor (`ledger.py`). `Neo4jClient.write_observer` and `ArangoHTTPClient.write_observer` tell it about writes that bypass a provider method |
| `record_choice.py` | The one rule for which record to cite when several accessible records share a `virtualRecordId`: the smallest record id. `check_access`, the Neo4j and ArangoDB maps and `dated_scope` call it; PostgreSQL sorts its candidates by id and keeps the first of each |
| `conditions.py`, `push_claim.py`, `edge_effects.py` | Shared types for conditional writes, push claims and edge-write results |
| `graph_db_factory.py`, `arango/arango.py`, `interface/graph_db.py` | The old `GraphDBFactory` / `ArangoService` / `IGraphService`. Only example scripts and `sources/client/asana` use them. Don't use them in new code |
| `../../exceptions/graph_db_exceptions.py` | `GraphQueryError`, `PermissionVerificationUnavailableError` and the other graph errors. `GraphUnavailableError` (a `GraphQueryError`, raised only by `ArangoHTTPClient.get_document(raise_on_error=True)` for 502/503/504) and `Neo4jUnavailableError` (a `RuntimeError`, raised by `Neo4jClient` when it has no driver or cannot rebuild one) mean the server could not serve; the message classifier retries a record they stopped |

## Rules

**On PostgreSQL, a graph call with no org bound raises; it never answers empty.**
Every `PgBase._q` call opens a unit of work for the ambient org, and `KernelDB` raises `MissingOrgContext` when none is bound. Methods that read `current_org_id()` raise first. A missing org is a bug in the caller. It is not an empty graph. Neo4j and ArangoDB don't scope their queries by the bound org, so code that works there can still fail on PostgreSQL. Pinned by `test_a_call_without_an_org_fails_instead_of_answering_empty` in `tests/integration/graph_db/postgres/test_core.py`.

**Background jobs, boot steps and scans run org by org.**
List the orgs under `org_context.system(reason)`, then do each org's work under `org_context.for_org(org_id, job=...)`. `app/core/org_jobs.for_each_org` does both and returns the orgs whose work failed. A one-time job passes `raise_on_error=True`, so a failed org list isn't taken as "no orgs". Pinned by `tests/integration/graph_db/postgres/test_boot_steps.py`, `test_connector_sweeps_per_org.py` and `test_orphan_sweep_per_org.py`.

**Under `system`, only the vetted cross-org reads answer.**
`PgBase._system_read` runs the vetted `graph.system_*` functions: `get_all_orgs`, `get_document` and `get_documents_paginated` on the `apps` collection, and the code-graph sweeps' org list. Every other method needs one org, and under `system` it raises `SystemContextNotAllowed`. A cross-org read goes through a vetted `graph.system_*` function (`backend/db/versions/graph/vetted/`), never through an org-scoped method run without an org. Pinned by `test_a_system_scope_cannot_read_org_data_through_the_swallowing_readers` (`test_core.py`). The one cross-org user lookup on the interface, `get_graph_user_keys_by_mongo_user_ids_all_orgs`, may be called only from the callers `tests/unit/services/graph_db/test_system_scope_lookups_allowlist.py` allows.

**Inside `for_org`, still filter on `orgId`.**
Neo4j and ArangoDB ignore the bound org, so a read there returns every org's rows unless the query filters on `orgId`. Filter in the query. `org_jobs.of_org(docs, org_id)` also keeps docs with no `orgId`, so use it only in a per-org job whose work on such a doc is idempotent, never on a result a user sees.

**Pass the org to a user lookup.**
A user lookup (`get_user_by_user_id`, `get_caller_user`) made where the org is known passes it, so it reads that org's user: `org_id=org_id`, `org_id=self.data_entities_processor.org_id` in a connector, `org_id=current_org_id()` in a PostgreSQL mixin, or `**user_lookup_scope(org_id)` from `app.edition_config`. Pinned by `tests/unit/services/graph_db/test_user_lookup_org_scoping.py`, which scans `app/` for a lookup that leaves the org out of a function that has it (a connector's `self.created_by` counts as having it), and for a caller that stops passing it.

**A read made while a transaction is open is made in that transaction.**
Pass `transaction=` on, also to a helper that takes the provider. On PostgreSQL a read without it takes a second pool connection while the caller holds the first, so as many callers as the pool has connections all wait for each other. Pinned for the deletes by `test_more_deletes_at_once_than_pool_connections_all_finish` in `tests/integration/graph_db/postgres/test_hierarchy.py`.

**Ask for the failure: pass `raise_on_error=True` when you act on absence.**
Root AGENTS.md ("Logging and errors") says an outage is not an absence. In this folder, many interface methods take `raise_on_error`. Without it they answer `None` or `[]` when the read fails. If the caller acts on absence (answers 404 or "no access", deletes, or stops paging), pass `raise_on_error=True`. The provider then raises `GraphQueryError`, the store's own error, or `PermissionVerificationUnavailableError`. Routes use `get_document_or_503`, `get_record_or_503` and their siblings in `app/utils/user_lookup.py`. These turn a failure into a 503 with `DATABASE_UNREACHABLE`. The agent and template reads use `get_agent_or_503`, `check_agent_permission_or_503` and `get_template_or_503`, which go through `await_or_503`: only a failure the store could not answer just now (`error_class.retry_later`) is a 503, and any other stays the route's 500. A failed read never becomes a 404 or a 403. Pinned by `test_get_record_by_id_raise.py`, `test_record_access_check_raise.py`, `test_get_edges_to_node_raise.py`, `test_connector_listings_raise.py` and `test_agent_reads_raise.py` in `tests/unit/services/graph_db/`.

**An access check that can't answer raises `PermissionVerificationUnavailableError` with its default message.**
Raise it `from` the cause and never pass `str(exc)`. The driver's text (host, query, bound values) would otherwise reach every log line and tool result that prints the error. The exception's docstring says why. Pinned by `tests/unit/services/graph_db/test_permission_unavailable_text.py`.

**The connector gate does not read every edge of a grantee that holds many.**
On Neo4j, `_kh_gate_cypher` reads a grantee's PERMISSION edges to Apps from the grantee while it holds at most `GATE_GRANTEE_SCAN_MAX` PERMISSION edges (most are grants on records), and from the org's Apps (its `orgId`, or its `ORG_APP_RELATION` for an App without one) beyond. It picks the side with `getDegree`, not by expanding the edges, and reads the degree once per grantee, before both arms: Neo4j reads at read-committed, so two reads could see a grant committed in between and both arms skip. Either side must be complete on its own, and both apply the same App test. The switch is Neo4j-only: ArangoDB's edge index answers the App hop from `_to` without reading an edge, so there the switch cost a few milliseconds and saved nothing. On ArangoDB, `_kh_gate_aql` filters the viewer's edges on `_to` before it reads an edge's `type`, since reading the type reads every edge document. On PostgreSQL, the apps arm of `_GATE_SQL` reads each grantee's edges to Apps by `edges_app_by_grantee` (graph_0033: the edges to Apps by edge kind, holder, the holder's collection, then `ekey`, whose predicate also holds `from_id >= ''`: a read that leaves the holder open cannot plan on it, so a read of an App's edges by `to_id` keeps `edges_by_target`), one seek per grantee id, principal collection and kind, and each App by its key afterwards. The seek asks for `ekey`'s order, which the primary key cannot give from the same leading columns, and the statement runs under `kg.reader.seeks` (no sorts), so the planner takes this index whatever the statistics say. The primary key puts `to_coll` after `to_id`, so a holder's range there also holds its grants on records (an organization's holds every record shared with the whole org). Reading from each App instead read every grant into every App of the org, which grew with its users. With stale statistics (a large insert before the next analyse) the planner can read the gate's other arms by org and edge kind instead of the grantee's key, so a slow gate after a bulk load is first a statistics question. `test_access_gate_one.py` pins the plan and the cost. A change to the gate must keep `tests/permissions/test_connector_gate_by_org.py` green: it compares the gate with a frozen copy of the gate text from before the switch (the shared helpers that copy calls, such as `cypher_app_in_org`, are today's).

**The gate admits only a served app, and says why an off app is hidden from its markers, never from `isActive`.**
Every arm of the three gates tests `app_visibility` (`cypher_app_served`, `aql_app_served`, `sql_app_served`; `is_app_served` in Python for an app a caller adds to the gate): not being deleted, and not hidden while off. Hidden needs the connector's `recordsWhenOff` setting to be hide (absent is keep, anything unknown is hide) and one of: the admin-off marker `adminOffAt` (written by the toggle's off); `configSaveOffAt` older than `CONFIG_SAVE_GRACE_MS`, 30 minutes (the toggle's off for a configuration save, so an abandoned save does not keep records readable with no end); or `credentialsRevokedAt` older than a day (written when token refresh gives up, cleared by a successful sign-in). The windows end at read time in the store's clock, never by a timer, so a restart cannot lose one. A turn on clears `adminOffAt` and `configSaveOffAt` only after its `appEnabled` is published (`_clear_off_markers` in `connectors/api/router.py`): a failed handoff leaves the records hidden, and a retried on clears them. `isActive` has four writers with different reasons, so it is not read. A writer of any of these fields calls `notify_connector_permissions_changed` after it commits.
A reader from before this gate ignores these fields: during a rollback, or a rollout that runs both versions, a hidden connector's records can be read through an older node until every node runs this version. Finish such a rollout quickly, and keep older nodes off read traffic where hiding must hold. Older writers matter too: an older connectors service that turns a connector off writes no admin-off marker, so a `hide` connector it turned off keeps serving even once every node runs this version. After such a rollout, turn off again (through this version) each `hide` connector that is off with no marker; that off records the admin's marker. Pinned by `tests/integration/graph_db/connector_off_twin_support.py` (all three stores) and `tests/unit/services/graph_db/test_app_served.py`.

**A listing of an unbounded set pages by keyset, and limits before it reads what hangs off each row.**
A connector's records (`get_records_by_status`), and any set that other writers change while a job walks it, are listed with `after_key`, never with an offset: an offset page re-reads every earlier page, and a row that leaves the set mid-walk makes the next page skip a neighbour. The providers refuse an `offset` (`ValueError`); a connector walks with `iter_record_pages` (`app/connectors/core/base/data_processor/record_pages.py`). In the query, limit the main rows in index order first (Neo4j: `USING INDEX`, the `ORDER BY` names every property of the index, one seek per status), then read the type, edges or other joins for that page. Read first, an `IS_OF_TYPE` expand, `collect` and sort ran over the whole connector for every page (3.8M db hits per page at 300k records). Keep an OR out of the predicate (`cypher_record_visibility_flat`): `isDeleted IS NULL OR isDeleted = false` splits the seek into a `Union` and a sort of the connector when nothing is deleted. Pinned by `tests/integration/graph_db/test_record_listing_keyset_real_backends.py`, `postgres/test_record_listing_keyset.py` and `tests/unit/connectors/core/test_record_listing_keyset.py`.

**Write the edges to a shared node last.**
Creating an edge locks its target until the commit. A department, category, language or topic is linked by every record that has it, so a transaction that wrote that edge early made every other classification queue on the node for the rest of its transaction, holding the record's own lock (1.6 s waits, and the record's status writes behind them). `GraphDBTransformer` writes the edges it creates as the last statements of the transaction, in one fixed order (department, category, language, topic), so a waiting transaction no longer holds the rest of its work. That order covers creates only: `_reconcile_edges` then deletes the stale edges of each kind, and a re-classification that swaps two hubs in opposite orders can still deadlock on Neo4j (recovered by the retry; the same rate as before). Ordering the deletes too, and the other writers of hub edges, is the follow-up NQ2. Pinned by `tests/unit/modules/transformers/test_graphdb_hub_edges_last.py`.

**`db.query.slow` carries `server_ms` on Neo4j.**
A slow record whose `server_ms` is a few milliseconds waited for a pooled connection or the event loop; it is not a heavy statement. Read it before you tune a query that shows up as slow.

**Provider `except` handlers follow the logging contract.**
A handler that re-raises logs nothing. A handler that answers a default writes one `graph.provider.failed`, and a step that carries on writes one `graph.provider.step_failed`. Both go through `log_failure(..., include_error_text=False)`, and any `if raise_on_error: raise` comes before the log call. Never put a driver error's `{e}` or `str(e)` in a log line, or in the message of an exception raised from it (`GraphQueryError`, `GraphLockUnavailableError`, `UniqueConstraintViolation`): raise `from` it with a message of our own. A classifier that finds a store's code in an error's text (`[1200]`, `[18]`) matches through `error_text_matches` (`errors.py`), which also reads the cause of these three, so the fixed message does not change what is retried. Pinned by `tests/unit/services/graph_db/test_fixed_message_errors_keep_their_retry_class.py`. The details are in [docs/logging.md](../../../../../docs/logging.md), "Database queries (Python)". Pinned by `tests/unit/services/graph_db/test_provider_failure_logs_no_driver_text.py`. `GraphDBProviderFactory` re-raises a failure to build or connect a provider without a line of its own; the caller that handles it logs it once. Pinned by `tests/unit/services/graph_db/test_graph_db_factory.py`.

**A job that walks a set other writers change pages with a keyset, never `SKIP`.**
An offset page costs the rows it skips (at a million records the stranded sweep's page read 1.9M index entries to return 100) and loses a record for each one that leaves the set behind the cursor. Page with the last key (`get_documents_paginated(after_key=...)`, or a keyset method of the interface such as `get_waiting_record_page`, `get_virtual_record_mappings_page`) and read the seek of one index in its own order: the `ORDER BY` names the index's properties in sequence, or Neo4j sorts every match. Pinned by `tests/unit/test_recovery_jobs_page_by_key.py` (no offset read in a recovery module beyond its reviewed list: keyword, positional, `**`, any interface method with a `skip`/`offset` parameter) and by the plan and db-hit checks in `tests/integration/graph_db/test_waiting_record_pages_real_backends.py`.

**A Neo4j index hint is `USING INDEX SEEK`, has an unhinted twin, and its fallback is noticed.**
Without `dbms.cypher.hints_error` the server answers a hint on an index that is missing or still populating with a notification and plans without it; right after a bulk load, with no statistics, a plain `USING INDEX` takes an ordered scan with a filter. Run a hinted read through `_execute_hinted`, which reads the `HintedIndexNotFound` notification and runs the unhinted twin, said once per index. ArangoDB: name the index (found by its definition) with `forceIndexHint`. `_execute_hinted` runs a statement twice while its index is missing or populating (hinted, then unhinted): use it for reads, never for a write. A recovery scan (a job that can wait a pass) passes `background=True` instead: with its index missing or populating it raises `GraphIndexNotReady` and runs neither statement, and the job skips that scan for the pass. A job whose index is created at schema setup only (Neo4j, ArangoDB) cannot count on that build having worked: the version-time pending reads ask for a missing index again, throttled (`_PENDING_INDEX_RETRY_SECONDS`), and on ArangoDB without awaiting it, as its create call answers only when the build is done. Readiness is asked by the index's definition (label and properties), not its name, as an equivalent index under another name satisfies the hint. Pinned by `test_neo4j_hinted_queries.py::TestAHintTheServerIgnoresIsNotSilent`.

**A read of one repository goes by the index on its record group, on every store.**
Such a read filters on `orgId` and `recordGroupId`. Neo4j uses a composite index only for a statement that says something of each of its properties, so `_repository_seek` adds that the last one is set (`indexingStatus` on a record, `id` on a block: every node has it) and hints the index; a keyset walk starts at `after_key=""`, because a first page with no cursor is another statement, without the index's last property, and `_KEYSET_PARTIAL_SEEKS` hints its pages. ArangoDB's optimizer picks among the indexes that start with `orgId` by estimates that change from one minute to the next, so `_repository_hint` names the one to use. PostgreSQL reads the records of a group through `graph.records_page_by_group` (`_records_of_repository`); its blocks have no index on the group yet. Without this a code edge build read the whole organisation, or every block of the store, several times over for one repository. Pinned by `tests/integration/graph_db/test_repository_reads_real_backends.py`, which profiles the statements the build sends, and `postgres/test_repository_reads.py`.

**Every PostgreSQL method that writes the graph is listed in `postgres/kg/registry.py`.**
`WRITERS` marks each one `projected` or `no_projection` (with the reason). A writer missing from the list fails `test_the_registry_lists_every_writer_of_the_provider` (`tests/integration/graph_db/postgres/test_kg_guard.py`). If it runs unlisted under `PG_KG_GUARD=strict`, it raises.

**A connector's stored hierarchy depths are read only while it is depth-ready.**
`kg.records.hdepth` (kg_0035, `postgres/kg/depth.py`) is read by a depth-bounded listing in the default order, updatedAt desc (`kgl.DEPTH_SORTS`, `kgl.depth_scopes` over kg_0036's `records_depth_updated`; any other order walks each row), only while `kg.projection_state.depth_ready` is positive in the same snapshot. The trigger `kg.depth_stale()` gives a row added to a ready connector its depth from its parent in the same statement, and clears ready in the writer's transaction for every connector whose stored depths a statement on `kg.records` or `kg.links` makes wrong (a move, a hierarchy link, a row whose depth could not be derived, the children of an added or deleted row), so a writer of those tables needs no depth code of its own. Only `depth.recompute` sets it, in one conditional statement after all its depth writes, and only if its pending token still stands; a walk that meets another connector's rows never sets it. Do not write `hdepth` or `depth_ready` anywhere else. Pinned by `tests/integration/graph_db/postgres/test_kg_depth.py` and `test_a_hierarchy_change_clears_the_depths_of_both_ends_in_the_writers_transaction` (`backend/db/tests/test_kg_writers.py`).

**A writer of person-role edges notes the pair before the edge, and never writes a set back.**
`batch_create_entity_relations` and `replace_record_entity_relations` add the record type and role of each person-role edge to its connector (`roleCarriers`, see [docs/record-query.md](../../../../../docs/record-query.md), "Role carriers") before the edges are written, whatever the transaction: a stop between the two leaves an extra pair (it only widens recall), never an edge whose pair is missing. A pair is added as a write of its own (a property per pair on Neo4j, an `UPDATE` that fails with 1200 rather than overwrite on ArangoDB), never as a set read, extended and written back. The connector's set is exact only for the `role_carriers_version` it was backfilled under, and one process pages a connector at a time (`roleCarriersClaim`). Pinned by `test_role_carrier_writes.py`, `test_role_carrier_backfill_pages.py` and the role-carrier cases of `tests/integration/graph_db/test_record_query_real_backends.py`.

**Only what kg.records and kg.links decide is kept per kg epoch.**
The epoch (`kg/read.py` `EPOCH`, kg_0034's write marks) moves on every statement that writes kg.records or kg.links, and on nothing else: not on a grant, a grant mark, a group membership (kg.scope_members, kg.principal_closure), a connector turned on or off, or a graph-only change. So a value kept in an `EpochKept` (`CLASSES_KEPT`, `ROOT_FACTS_KEPT`) or in `LITERALS_KEPT` is derived from those two tables (and rows only ever written with them, such as a connector's content-addressed classes), is read in statements that each carry the epoch they saw, and is kept only when every one saw the same epoch. A viewer's grants, a distrust and whether kg serves a connector are read per request. Units of one epoch that find a connector's index missing share one build (`read._BUILDING`), and each served connector's index is built off the request path (`kh_warm_classes`): by `kh_warm_before_serving` before a Knowledge Hub read worker or the query service takes requests (within `KH_WARM_BUDGET_SECONDS`; a failure logs and serves), then by the Knowledge Hub plan keeper every `KH_PLAN_KEEPER_SECONDS`, so a first page or navigation does not read the connector's literals. Pinned by `tests/integration/graph_db/postgres/test_kg_class_cache.py` and `test_kg_root_facts.py`.

**No generic read returns a memory item.**
Memory's own collections (`memory_collections.py`: `memoryItems`, where a chat record's node lives) are not in `CollectionNames`, so they join no generic transaction, schema listing or record read. ArangoDB and Neo4j create them in `ensure_schema` beside `extra_node_collections()`; PostgreSQL keeps them in `graph.nodes`, so its `list_node_collections` and explorer reads leave them out by name, as the other stores' do by construction. A memory node has no edge and no content field. Pinned on all three stores by `tests/integration/graph_db/memory_chat_nodes_contract.py`.

**`ArangoHTTPClient` asks through its own database, never `_system`.**
The app's ArangoDB login (`ARANGO_APP_USERNAME`, written by `arango-users` in Compose) has read-write on its database and no access to `_system`, so a call to `/_api/...` or `/_admin/...` without `/_db/<name>/` answers 401 for it. Use `/_db/{self.database}/...`; only `create_database` asks `_system`, and only root needs it. The health checks ask through `arango_server_version` (`app/health/health.py`) for the same reason. Pinned by `test_connect_asks_through_the_database_not_system` and `TestDatabaseExists` (`test_arango_http_client.py`).

## Arming

`REGISTRY_COMPLETE` in `capture/runtime.py` stays `False`, which makes an armed switch refuse every graph call, until all of these hold, each with a test:

- **Every write method has a capture spec**, and `execute_query` is refused or captured while armed.
- **A transaction that ends anywhere settles its writes.** The clients' own commit and abort (helpers that commit inside the provider, an ArangoDB stream transaction that expires idle, a Neo4j transaction the driver rolls back) end the transaction's tickets, and a transaction's tickets are held at most `T_write` after its last captured call settled. Today only the provider's `commit_transaction` and `rollback_transaction` do, so a transaction that ends elsewhere holds the floor until the process restarts.
- **A marker for a write inside an open source transaction holds the floor until that transaction ends.** Today a bypass or DDL marker is recorded at once, so the copy can re-read the collection before the transaction commits.
- **Every armed write carries a server-side time limit at or below `T_write`** (Neo4j transaction timeout, AQL `maxRuntime`): the ledger's hold after an abnormal end is only as good as that limit. Neo4j's default is none.
- **A process keeps reading the switch and sending its heartbeat once a switch is configured**, from its first read on: today a first read of `off` is final, so a process started before a move is planned never learns of it.
- **The heartbeat row exists before the process's first intent can commit, and its floor is never empty** (`capture/ledger.py`).
- **The heartbeat retries kept markers and reports "markers pending"**, and a pending marker blocks the copy's barrier and the fence. Today a marker that could not be recorded is retried only by the next captured write, so a process that stops writing keeps it unrecorded.

Collection DDL (`create_collection`, `create_graph`) is not reported: it adds no document or edge, so there is nothing for the copy to re-read.

## Decisions

- **PostgreSQL fails closed on a missing org.** Row-level security scopes every statement to the bound org, so code with no org raises instead of reading everyone's rows. Answering empty for a missing org was rejected because callers act on empty. The cost is that every cross-org caller must run org by org. These PRs fixed callers that worked on Neo4j and ArangoDB but failed on PostgreSQL: the token refresh scan (#5534), the stale sync-state reset and `for_each_org` (#5560), the queued-sync drain (#5623), query service start-up (#5625) and the `connector_active` gauge (#6241).
- **A failed read raises; it does not answer empty.** Before these changes, an empty list could mean either "matched nothing" or "the store is down". Safety gates and deletes acted on the empty list. `GraphQueryError` (see its docstring) and `PermissionVerificationUnavailableError` separate the two, and callers answer 503: an agent reading a record (#6003), the record-content routes (#6066), the record access check (#6177), the connector lists and knowledge-graph lookup, which take `raise_on_error` on the connector-listing reads (the default stays soft for the code graph, Slack thread and agent readers, which read `[]` as nothing to do), and the agent and template routes, which take `raise_on_error` on the agent reads (the default stays soft for the harness worker, which keeps its final refusal). Those routes read inside `await_or_503`, so only a failure the store could not answer just now (`error_class.retry_later`) becomes the 503; any other failure stays the route's 500.
- **Providers log once and never log driver text.** The provider used to write its own `... {str(e)}` line on top of the client's record. That duplicated the failure and printed bound values. Now the client's record and the handler that catches the error are the only lines (#6061, #6238, #6257).

## Changing this code

### Adding a provider method

1. Declare it on `IGraphDBProvider` with its contract in the docstring. Say what it raises, and whether it takes `raise_on_error`.
2. Implement it in `neo4j_provider.py`, `arango_http_provider.py` and the matching PostgreSQL mixin, as the root parity rule requires. If PostgreSQL can't serve it yet, leave the mixin without it. `provider.py` then stubs it to raise `NotImplementedInPostgres`.
3. An `org_id` parameter is checked by `instrument_org_methods`, so the caller has to bind that same org. Don't take an `org_id` from a request body.
4. For a PostgreSQL write to `graph.nodes` or `graph.edges`, add the method to `WRITERS` in `postgres/kg/registry.py`.
5. Write `except` handlers the way the logging rule above says.
6. Add real-store tests, including a PostgreSQL test that calls it without an org.

### Calling the graph from a job, boot step or scan

1. Use `for_each_org`, or `system` for the list and `for_org` for each org's work.
2. Start long-lived work with `spawn_detached` (see [docs/org-context.md](../../../../../docs/org-context.md), "Long-lived work").
3. Read any per-org setting inside the org it applies to.
4. Add a PostgreSQL test that runs the job in an empty `contextvars.Context()`, as `test_boot_steps.py` does.

### Editing a provider method

- Change the behaviour on all three stores in the same PR, or say in the PR which store lags and why.
- Don't turn a raise into a default answer. A caller may rely on telling the two apart.

### Removing a provider method

- Remove it from the interface, all three providers, `postgres/kg/registry.py` if it is listed there, and `RAISING_DEFAULTS_NOT_ON_POSTGRES` in `test_postgres_provider.py` if it is listed there.

## Tests

From `backend/python` with the venv active:

```bash
pytest tests/unit/services/graph_db                      # no services needed
pytest tests/unit/services/graph_db/test_postgres_provider.py tests/unit/services/graph_db/test_provider_failure_logs_no_driver_text.py
```

- `test_postgres_provider.py` checks that every interface method is implemented or stubbed, that a stub raises `NotImplementedInPostgres`, and that each raising interface default is overridden on PostgreSQL or listed with a reason.
- Real-store tests in `tests/integration/graph_db/` need running stores. Neo4j and ArangoDB use `NEO4J_IT_URI` and `ARANGO_IT_URL` (see `.github/workflows/backend-matrix.yml`). The tests in `postgres/` need a migrated database in `PG_CORE_URL` (`scripts/prepare_pg_test_db.sh` creates one). Without it they skip.
- In CI, a skip is a failure. `pg-runtime` fails any skipped case. `backend-matrix` does too, unless the reason begins `not applicable on <store>:`. For a test that applies to one store, use the `arango_only` or `neo4j_only` marker, which leaves it out of the other store's collection. `pg-runtime` runs the PostgreSQL folder in shards. Each shard checks its own collection, so a new test file needs no count change.

## Keeping this file true

Update this file in the same PR when you change a rule, a decision, a file name or a checklist here. Examples: a new vetted system read, a change to how `PgBase._q` binds the org, or a new error type callers must map. Cite files and symbols, not line numbers.
