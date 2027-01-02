# Record index

One document per record: its typed attributes and the fields that say who may read it. The graph stays the source of truth;
the index is a projection of it, rebuilt by a backfill and stamped with each record's version.

## Document

| Field | Holds |
| --- | --- |
| `orgId`, `recordId`, `recordVersion`, `schemaVersion` | identity; `schemaVersion` is `RECORD_INDEX_SCHEMA_VERSION`, part of the collection name |
| `connectorName`, `recordType` | for operators; filters use attributes |
| `attr_kw` | `"key=value"` keywords. Value fields upper case, text fields lower case |
| `attr_num`, `attr_date` | `{"k": key, "v": value}` objects, matched per element; dates are epoch ms |
| `connectorIds`, `recordGroupIds`, `rootRecordGroupIds`, `scopeStamp`, `pathIds`, `aclScope`, `scopeFieldsVersion`, `scopeGeneration` | the scope fields vector points carry (`app/services/permissions/scope_fields.py`) |

Keys: a core field by its name (`status`, `created`); a catalog attribute by `<connector id>/<field id>`, or `*/<id>` for a
domain pack's cross-source attribute. Catalog keys always hold a `/`, core keys never do.

## Access

The same `ScopeFilter` that admits a vector point admits a document: `scope_expr.admits` and the store's translation of it.
Inherited access is stored as the container id, so a re-share writes nothing. A record that cannot be stamped exactly is
written `legacy`, which no filter admits. Every `RecordIndex` read takes a `ScopeFilter`; there is no unscoped read.

A query names one of three sets of the same filter (`RecordIndexQuery.arm`): `ADMITTED` (the stamps decide and admit),
`UNDECIDED` (the stamps cannot decide: a connector not current, a path under a pending root, a container connector being
synced or blocked, a `legacy` or stale document) and `CANDIDATES`, their union. `scope_expr.stamp_admits`, `stamp_hides` and
`undecided` partition every document (`test_scope_partition.py`); the undecided ones are admitted by the graph, so a count is
exact from the index alone only when the connector is `app_is_exact` and its undecided count is 0, and otherwise is the
admitted count plus the graph's answer on the undecided ids.

### Who writes the scope part

Writes are split. A document's attributes are written by the record index backfill; its scope part
(`SCOPE_PART_KEYS`: the stamp, path, scopes, version, generation and membership) is written by the backfill only for the
documents it inserts, and after that only by the scope jobs, under `scopeFence` (a write carries its start time in microseconds
and is refused where the stored fence is as new or newer):

- **Insert, then settle (the seqlock).** The backfill inserts every new document on the stale marker (`legacy`, version 0),
  so a run that stops after the insert leaves work the sweep finds, never a stamp nobody checked. A document already there keeps
  its scope part, and a retry of the page leaves it alone. The backfill reads the connector's structure generation, unsafe mark
  and pending roots before it reads a page from the graph, again after, and a third time once the insert has landed. If all
  three agree and no root is pending, the documents this page inserted take the stamps it read, in one write fenced just above
  the insert's fence and matched to the insert's own token: it lands on the marker the page inserted, never on a stamp a scope
  job wrote since, nor on a document another writer deleted and inserted again. Otherwise, or if that write does not finish,
  they stay on the marker until the sweep stamps them. So does a record whose access could not be read (a failed graph read,
  or one that moved between two reads): only a refusal by the stamp rules is settled as one. A document another writer
  inserted first keeps that writer's scope part and takes this write's attributes.
- **Rewrite.** `ScopeRewriteJob` stamps the documents of a rewritten subtree after its vector points, under the same epoch
  checks, reads them back, and leaves the root pending if any did not end exact. A change that names no structure but
  changes a named stamp keeps the root too.
- **Back-fill.** Each page of `ScopeBackfill` stamps the page's documents as well.
- **Sweep.** `ScopeSweep` (every 300 s in the indexing service) back-fills a connector never back-filled for this
  version and generation, up to 60 s of pages per pass, and then stamps the documents of current connectors that carry no stamp
  of this version and generation (`unstamped_ids`, 2,000 per pass), under the connector's lease. A connector whose step
  failed, that one included, is not tried again until its backoff has passed.

`RecordIndexScope` (`app/modules/record_index/scope_target.py`) is the one writer: per record it writes only documents that
exist, reads each back, re-reads the graph, and gives a record up to three rounds; whatever is still wrong ends on the stale
marker, and a marker that does not land raises. The writers are on by default (`permissions.mode.SCOPE_FIELDS_ON`, a constant).

### Rolling upgrade

The release that turns the writers on runs, during a rolling upgrade, beside processes of the previous release. Those processes
track no structural change, and nothing tells the new ones when the last of them has stopped. So the sweep's first pass can
finish while an old process still moves records without marking the connector stale. While the filter mode is `legacy` (the
default), nothing reads the stamps and this costs nothing.

The switch to scoped reads is where trust starts:

- **A connector.** The mode route (`PATCH /api/v1/connectors/{id}/permissions/filter`) stores the mode as `scopes:marked`
  (`currency.SWITCHED_SCOPES`) and a new unsafe mark in one write. The connector's stamps are read only from a pass that started
  after the switch, which the sweep runs in the background. Every switch into `scopes` costs one such pass. The API still answers
  `scopes`; the stored value never leaves `currency.py`.
- **A plain `scopes`.** This covers one written by an older release's route, one stored before this release, and a hand edit.
  Such a connector is read legacy, and its status names `switch_again`. The proof of the switch is the mode value itself, not a
  field beside it: an older release's route writes only the mode, so its writes replace the proof, and a legacy-then-scopes pair
  of them cannot leave an earlier switch trusted. A `legacy` or `inherit` from any release is honoured. An older pod reads a
  switched connector as legacy (fail closed). Nothing but the route writes the switched value: a sweep or a start-up repair would
  run inside the rollout.
- **The deployment default.** When `ACL_FILTER_MODE=scopes` is first set, and again after each time it was off, the scope
  generation moves once (`generation._serving`). Each such move re-passes every connector. Each process reads the switch from
  its own environment at start, and the last start decides: a process that starts with the default off records the switch as
  off, and the next start with `scopes` moves the generation again. So change `ACL_FILTER_MODE` for every Python service in one
  rollout. A pod that still has the old value and restarts during the rollout costs one more move, and every connector is
  re-passed again. A move never makes an older stamp trusted: a stamp is trusted only at the current generation. The lines
  `scope_generation.serving_off_recorded` and `scope_generation.serving_cycle_created` show why the connectors re-passed. The
  maintenance commands (`app.scripts.scope_projection`, `app.scripts.record_index_backfill`) are not starts: whatever their own
  `ACL_FILTER_MODE`, they record nothing about the default and use the generation the services made.

Before you turn on scoped reads:

- Switch a connector, or the deployment, to `scopes` only after the rollout has finished and no pod of the previous release is
  running.
- Do not set `ACL_FILTER_MODE=scopes` in the same upgrade that brings this release. A process that does both in one start emits
  `permission.serving.switched_on_with_fields`.
- If you did either, wait for the rollout to finish, then recover:
  - for a connector, switch it again;
  - for the deployment, set `ACL_SCOPE_GENERATION` above the current generation and restart every service: that is what makes
    each one use the new generation. A service that was not restarted moves up to it the next time it reads the shared
    generation and the read works (`generation.refresh_scope_generation`, every 60 seconds and at the start of every sweep
    round), never down; it logs `scope_generation.followed` when it moves and `scope_generation.refresh_failed` when a read
    fails, and the time alone does not prove it has moved.
- After a roll-back to an older release, the upgrade that returns to this one needs the same deployment recovery once its rollout
  has finished: an older release records no switch of the default and may track no structural change, so the generation may not
  move for the time it ran.

Scoped search still checks every hit against the graph, so until you recover, a stale stamp costs recall, never access.

## Backends

`IVectorDBService.record_index()` returns the backend's index, or None. Capabilities: `exact_count`, `facets` (exact
per-value counts, never approximate facets), `nested_range`, `substring`. A query that needs a missing capability runs on the
graph.

Qdrant (`qdrant/record_index.py`), configured from a measured run at 1M records:

- no vectors, one optimizer thread, payload on disk;
- payload indexes on disk; filter links in HNSW (`enable_hnsw`) only on access fields, on servers from 1.20;
- `orgId` is a plain keyword index, as on the other collections, so the org filter is index-backed with one org or many;
- writes with `wait=true` read the status as text, and only `completed` counts as written: past the wait timeout the server
  answers `wait_timeout` and keeps applying the write.

## Attribute catalog

The definition is `app/modules/attributes/definition.py` (re-exported from `app/modules/record_index/catalog.py`). It merges
this catalog's definition with the record-metadata property (`app/modules/attributes/adapters.py`): key, label, type
(keyword, number, date, bool, enum, person, reference, text), source, origin (`connector`, `pack:<name>`, `org`,
`discovered`), description, aliases and visibility (`record`, or `restricted` for per-user field security), plus claim
methods, cardinality, value class, enum options, capabilities, applicability contexts, `row_only`, `volatile`, values chunk,
status and a catalog-assigned `key_epoch`. An applicability context is a conjunction over connector, record group,
record type, form and object type, stored with camelCase keys (`recordGroup`, `recordType`, `objectType`); a row naming
a dimension this release does not know fails the load. `applies_to` is three-valued: in, out, or unknown when the
subject lacks a dimension a context names. Nothing writes a context yet, and the index counts no empties, so
applicability is not part of `projection_shape`. Restricted and row-only definitions fail closed: never indexed, never listed,
until their grant source exists. Keys follow `app/modules/attributes/keys.py` (unfrozen); the registry's `*/` keys are in
`app/modules/attributes/core_keys.py`.

**v1 layout** (`/services/recordIndex/catalog/<org>/<scope>/`, pages of 500 definitions rewritten in place, so a reader
between two page writes could miss one): read only, for a scope with no v2 pointer, and never written. A v2 save deletes
the v1 pages it read and seals the directory (see [Rollback](#rollback)).

**v2 store** (`app/modules/attributes/catalog_store.py`, `GenerationalCatalogStore`, the store of record: a connector's
attribute kit saves through it and `describe` reads it through `record_index/lookup.py`'s cache): each save is a new generation of
immutable pages under `/services/attributeCatalog/v2/<org>/<scope>/g/<generation>/`, at most 500 definitions and
`CATALOG_PAGE_MAX_STORED_BYTES` as stored (the store's ASCII `json.dumps`, so non-ASCII text counts as its escapes,
then hex ciphertext; etcd refuses a request past 1.5 MiB), then one
`compare_and_set_config` swaps the scope's `pointer`, so a reader sees one whole save. An unchanged save on a sealed scope
writes nothing but `collect`'s deletes of generations past their grace: a settled scope's syncs are what collect it. A
generation the pointer left, or one never pointed at, is deleted `CATALOG_GC_GRACE_S` after it stopped being current or was
created. Pages are created, never overwritten (`create_config_if_absent`). Delete safety comes from the pointer's
compare-and-set, not from clocks: before its first delete `collect` swaps the pointer it read to the same pointer with
`fence` one higher and deletes only if that swap wins, so a save that read the older pointer can no longer publish, and
a save that published first makes the fence lose and nothing is deleted. The grace only spares a reader still on a
generation the pointer left. A save that changes a projection-shaping field bumps that key's epoch in the generation the swap publishes: each
row carries its epoch, and the pointer holds only a scope-wide `epoch_floor` (the highest epoch of any removed key), so
it stays a few kilobytes whatever the key count or churn. A key new to the scope starts above the floor, so one that
comes back is always bumped. A key over `MAX_KEY_CHARS` is left out of
the save and counted (`attribute_catalog.keys_refused`); the rest of the scope is saved. A scope with no v2 pointer is
read from v1, and its first save compares epochs with the v1 pages. After its swap a save deletes the v1 pages it read
(each only if unchanged since, `delete_config_if_unchanged`), writes the seal with a token of its own, reads it back and
marks the pointer `v1_sealed` with the token it read (see [Rollback](#rollback)). A mark
that a `collect` fence beat is tried again on the fenced pointer while the generation is still current. A save that
cannot mark raises `CatalogWriteConflict`, and so does one whose generation a later save replaced and has not marked
yet (the later writer may have died; this save's snapshots do not cover its generation). When the pointer it finds is
already marked, by this generation's other sealer, by a later save that marked its own generation, or by a later save
that published over the sealed scope with the mark a heal kept, the save returns
without marking: a replacement is reported as a conflict only while it is unmarked, so a caller cannot use the
exception to learn of every replacement. Either way a save that returned left its scope sealed, so registration that
succeeded is evidence the scope is sealed. A pointer
an older build left with a `closing` list is still read, and the next swap drops it. Parsed generations
are cached by id up to `CATALOG_CACHE_BYTES`. Readers and writers move to it together, with the claim writers.

Values are compared in one form on every path: `app/modules/attributes/canonical.py` (NFC, trimmed, case by field kind),
used by the document builder and the graph evaluator alike, always on the whole value. Only the index's stored term is
bounded: a value over 256 characters is stored as a prefix plus a digest of the whole (`index_keyword`), so two long
values that share a prefix stay two terms. Attribute keys are at most `MAX_KEY_CHARS` (512) encoded characters;
a longer one is refused with `KeyTooLong`.

The model never sees a listing. `find_records` `describe` with a name that is not a declared field looks it up: at most 10
matches, only from connectors the asker reads, each labelled with its source.

## Backfill

`python -m app.scripts.record_index_backfill --org ORG --connector APP [--restart] [--max-pages N]`

It refuses, with exit code 1 and one line saying why, when the vector store has no record index or the graph store does
not serve record query rows.

Pages a connector's records by key; per page reads record documents, record query rows and access; writes documents and
deletes those of deleted records. The checkpoint (`/services/recordIndex/backfill/<org>/<connector>`) moves only after the
index reports both writes `completed`. A checkpoint that cannot be read stops the run instead of starting it over. Run it in
the indexing service's environment: with key-value access enforced (`PG_KV_ACCESS`, the default) the indexing role reads
the catalog (both layouts, through `GenerationalCatalogStore`, `platform_0030`) and reads and writes the checkpoints, and the
connectors role writes the catalog (`platform_0019`, `platform_0027`, `backend/db/README.md`). It refuses, with exit code 1,
when the org's catalog cannot be read, a rolled-back scope included: built without its attributes, every document would
read as having none.

It runs only when an operator runs it, on purpose: nothing reads the index yet, so a background build would take CPU,
store and graph time from a first sync and its basic indexing and give a user nothing for it. The change that first reads
the index must first make the build automatic: a background job in the indexing service, paged and resumable like
this one, that yields to indexing work as the entity index rebuild does (`LoopShare`); and a sweep that deletes the
document of a record removed from the graph, which a page never meets. Until a connector's build is complete, its queries
keep the graph path.

## Sources

Any record can carry its source's own fields: `Record.source_attributes`, stored on the record as `sourceAttributes` (JSON
text every graph store holds, keyed by catalog key) and returned in record query rows. The record schema accepts the field
from this release, and a connector's records are written with it from a later one, once the connector joins
`entities.SOURCE_ATTRIBUTE_WRITERS` (read only through `entities.writes_values`; empty today, one connector joins at a
time): a schema change is expand-then-contract, so a process of the previous release never meets a record field it would
refuse. The list gates the read side too: a connector off it has its keys answer as unknown whatever its stored coverage
says (`Catalog.covered`), so taking one off stops its writes and its answers together. A connector that adds an adapter for its
custom fields does three things:

1. registers each field in the catalog (`AttributeKit.register`, which saves through `GenerationalCatalogStore.save_scope`) under its own connector id;
2. sets `source_attributes` on the records it writes, keyed by those catalog keys;
3. registers a field `Visibility.RESTRICTED` when the source shows or hides it per user (Salesforce field-level security,
   for example). A restricted attribute is never written to the index and never shown by a lookup until field grants are
   synced; registering such a field as `record` would show its values to everyone who can read the record.

Jira (`app/connectors/sources/atlassian/jira/custom_attributes.py`): each sync reads the site's field list once and
registers every number, date, select, multi-select, cascading-select, string-list and short-text custom field (up to
10,000 per site, which bounds the one catalog value; past it the count is logged as a warning). That is one call and one
store write per sync. Once records store attribute values, every issue search also asks for the first 500 of those fields
by field id (a field added later has a higher id, so it never pushes out one already kept) and sets their values on each
ticket; until then it asks for none, since each asked field is a field in every issue of every page. A sync that cannot
read the field list keeps the values a ticket holds. Jira has no per-user field security, so its attributes are `record`.

An opened Jira ticket (Cloud or Data Center) shows its custom fields without the catalog or stored values: the live read
that opening makes also asks for the site's own fields and prints the filled ones under `Custom Fields:`, with the site's
names (`app/connectors/sources/atlassian/jira/enrichment/site_fields.py`).

- **What is shown.** Jira's standard value types (selects, numbers, dates, people, text, labels, versions, URLs). A type that
  points at a project, and any type an app defines, is never shown: what it names could not be checked against what the
  reader may open. Text a person typed is shown as the description is.
- **Bounds.** 40 fields, 300 characters a value and 4,000 characters in all. Choices, numbers and dates come first, then
  lists, people and short text, then links and long text; within each, by field id. A last line counts the filled fields
  left out. Up to 500 fields are asked for, in the same order; a site with more is told how many were not looked up.
- **Two fields of one name.** Equal values print once; different ones both print, the later with its field id. The name is
  the one shown, so a site's `Story Points` is told apart from a `Story point estimate` shown as Story Points.
- **Text.** A name or value stays on its own line. A dot is put inside what the app would read as its own tag or citation
  (`<·record>`, `[7|ref·1]`; `app/utils/inert_text.py`); other text is unchanged. A person without a name or an option
  without a value is not shown.
- **Requests.** Opening a ticket makes one search. The field list is read once a day per connector and process, by one
  shared read beside the opens (`field_lists.py`), which ends after 30 seconds. One that fails, or whose account is not
  confirmed, is tried again by an open after 10 minutes, or at once with a new OAuth token. While there is no list yet the
  wait is 5 seconds, doubling to 1 minute as it goes on failing.
- **Waits.** With a list, however old, an open waits for its search only. The first open of a connector also waits for the
  list, and opens at the same time share that read; if it fails, later ones do not wait for the next. The live read ends
  after 30 seconds in all. When the process stops, its event loop cancels a read in progress and waits for it.
- **Whose list it is.** Cloud answers an expired token as an anonymous visitor, who is listed only what public projects
  use. The answer names its account in a header (`X-AAccountId`, or `X-AUSERNAME` on Data Center); without one, `GET
  /myself` is asked. A list read signed out (`anonymous`, or a 401 that names no missing scope) is never kept. When neither
  tells (a 403, a timeout), the list is used only while there is no confirmed one, and a line says the ticket may have more
  fields.
- **Failed reads.** A list is kept when a later read fails: an error, a timeout, or an answer that holds no fields. If there
  is none, or the section fails, a line says so, so a missing field is not taken for an empty one. The same line ends the
  stored text when the issue itself could not be read. A ticket with no Jira to ask (no client, or an address that is not
  allowed) gets none.
- **An issue found with a token that is not signed in** (a public one) is shown with the line that the ticket may have more
  fields. An answer that names its account stands by itself. For one that does not, it is decided as the ticket is shown:
  Jira must have confirmed the account in the last 10 minutes, or do so now through `/myself`, and the token must still be
  the one the issue was read with. An open waits at most half a second for that, and never past its 30 seconds. Every
  answer that names its account, failed ones too, renews those 10 minutes, or ends them when it is signed out.
- **An issue Jira no longer returns** (deleted, or hidden from the connector) gets a line of its own, once the
  search's answer names the account or `GET /myself` confirms it. An open waits half a
  second for that; a slower answer counts for the next 10 minutes. Without one, the issue counts as not read.

Salesforce (`app/connectors/sources/salesforce/custom_fields.py`) registers, from the describe answers its record steps
read anyway, the custom fields of deals, cases and tasks, every one `restricted` (field-level security decides per user),
a custom lookup to a user as a person and one to a deal, case or task as a record reference, both restricted too; and the
standard fields people filter on that no normalised field holds (a deal's stage, forecast category, lead source, type,
probability and record type; a case's origin, reason, escalation and record type). A standard field is `record` when
field-level security hides it from nobody who can read its object, by the rights the record steps follow in that sync,
and no attribute at all otherwise, so its value is never asked for.

Jira Data Center and the other sources (Linear, GitHub) register no custom fields: each needs its own adapter and
field-list read, like Jira Cloud's.

## Projector

`app/modules/record_index/projector.py` copies each record's resolved attributes into the index (document v2) and back
onto the graph node (`rv`). It ships off (`RECORD_INDEX_V2_WRITE`, and only after `attr_rev.ATTR_REV_WRITE`). Every
indexing replica runs it; there is no leader lease, so each rule below holds with two projectors on the same connector.

`attr_rev.ATTR_REV_WRITE` is on: every store bumps `attrRev` and `changedAt` on each record write and logs each delete, and
nothing reads them until a connector is on `SOURCE_ATTRIBUTE_WRITERS` or the projector is on. Turned off again, Neo4j and
PostgreSQL stop bumping and logging; ArangoDB keeps the computed values it was given and goes on bumping, with no deletion
log rows. The counter never goes back on any store. A write or delete made while the switch was off never reaches the
feed, so once the projector has run, the switch is not turned off again without this recovery when it is turned back on.
Clearing the projector's watermarks is not enough: the full pass that follows writes a record changed meanwhile at the
fence its document already holds, which the writer skips as superseded, and never visits a record deleted meanwhile,
which logged no row. What does bring both back is removing each affected connector's documents from the index
(`IndexWriterV2.purge(org_id, connector_id)`, `app/services/vector_db/record_index.py`) while no projector runs on any
replica: a page written by a projector still running could land after the purge. The next run reads the emptied index
as a reset, whether its last pass finished or stopped at a saved cursor, drops the connector's saved pass state and
projects every record still in the graph again, and a deleted record's document is gone with the rest. No command or
route runs that purge on its own yet (the projector calls it only when a connector is deleted, behind its own barrier
and a second pass). Until one ships, the switch stays on once the projector has run, and so a rollback that needs it
off (past stored chunks, or past the type-generation guard, both below) is supported only while the projector has never
run; once it has, those rollbacks wait for that command. The copy to PostgreSQL
(`app/migrations/graph_to_pg/`) leaves the deletion log out while the projector is off and refuses it once it is on.

- **Coverage is an overlay.** The coverage document (`attributes/coverage.py`) keeps the values pass's states in `keys`
  and the projector's marks beside them: `stale: {key: key_epoch}` and `first_pass`. `CoverageStore.load` answers the
  effective state (a marked key is `stale`; while `first_pass` holds, an `indexed` key reads `building`), and the values
  pass's rewrites carry the overlay through. The projector marks before it saves the state that names the pass, and a
  pass releases a key only up to the epoch it started with, so a crash between the two, or another replica marking a
  newer epoch, never leaves a key stale for ever nor clears it early. `stale` inside `keys` is unreadable.
- **Values chunks are stored and the later ones are read after the sync.** A key's values chunk is stored on its
  definition (`values_chunk`): the connector kit's definitions pass keeps it for every key still there and gives a new
  key the lowest chunk with room, so no key moves between chunks. Chunk 1 rides the sync's list request; chunks 2 to
  `MAX_VALUE_PASSES` are read by `connectors/core/attributes/values_passes.py` in a task beside the rest of the sync,
  over the records the sync wrote chunk 1 for, within a budget of rate-limit points (`MAX_VALUE_PASS_POINTS`, charged
  as the source bills: Jira takes one point a call and one an issue returned). The source stops the passes when its
  quota runs low or it refuses a call (`PassStopped`), and a background call is never retried, so the passes never
  spend the quota the sync needs. A stop or a lost lease cancels it with the sync; a failure is logged once and is
  not retried across syncs: a later sync reads the chunk again only for the records it writes chunk 1 for (those that
  changed, or every one on a full sync). A chunk's keys move from `building` to `indexed` only when its pass finished over a complete
  sync's records, every id it asked for answered or documented gone, and a later sync's chunk-1 pass leaves them
  `indexed`. **Rolling back:** a build from before stored chunks rewrites the catalog without placements, so it
  reads a later-chunk key as chunk 1 while its coverage still says `indexed`. Empty `SOURCE_ATTRIBUTE_WRITERS` and turn off
  `ATTR_REV_WRITE` (only while the record-index projector has never run; see the switch above) before rolling back past
  stored chunks, so no later-chunk value is written that the older build
  would misread; a later-chunk key is not reliable on the older build. Concurrent syncs of one Jira site in a process share one points budget for the hour (`SiteLedger`);
  separate processes do not, and stop on the quota headers. An issue whose `updated` is newer than the version the
  sync stored is left for the next sync, which reads it and its access first. Jira Cloud is the first connector that
  runs them; it reads each page with bulkfetch, whose answer
  accounts for every id asked.
- **A stale chunk is one token.** A key the source left empty has no claim, so it is not in the record's keys. When its
  values chunk is older than the record, that absence says nothing; the projection adds one token per such chunk
  (`values_pass.chunk_token`, `#c<n>`, at most `MAX_VALUE_PASSES`) to `attr_unknown` and `rv_unknown`, for chunks
  holding a filterable key of the connector that the source claims. `values_pass.key_is_unknown` is the only test of
  "unknown" a reader uses: a token speaks only for a source-claimed key the record holds no value for.
- **A retyped key is unknown until read again.** A save that changes a kept key's type or cardinality, or adds a key to a
  scope that already has a pointer (a removed key leaves no row, so one that returns looks new), raises the scope's
  `type_gen` in the catalog pointer and writes it on the key (`AttributeDefinition.type_gen`). Each chunk's write
  stamps the number its writer read before the source call (`"g<chunk>"` in `valuesAsOf`); a record whose stamp is
  older, or missing, is unknown for the key (`values_pass.connector_stale`), and the projection lists the key in
  `attr_unknown` and `rv_unknown` even when the record holds no claim on it. An extracted claim or a correction counts
  only when it carries the key's `type_gen` (`tg`). The kit demotes a retyped key to `building` until a pass reads every
  record again, before it saves the new type: when that demotion fails, the pass fails and the new type is not saved,
  so the next pass sees the change again. A save that heals a scope an older build rewrote gives every key a new
  `type_gen`, so the kit demotes every key. A reindex beside a sync stamps the number of the definitions it parsed its
  pages with, not one a sync saved after the fetch.
- **A lost catalog pointer does not reuse a number or turn the guard off.** The pointer is in the config store and the
  stamps are in the graph store, so a claim-writing connector's scope keeps a floor beside its records: one sync point
  (`attributeTypeGenFloor`, `{"floor": n}`, kept on a full sync, removed with the connector), raised to the count a save
  publishes before its pointer swap (`connectors/core/attributes/type_gen_floor.py`, `catalog_store.TypeGenFloor`). A
  save that finds a floor under no pointer, or under a pointer with no count (a build from before the floor saved the
  scope, see [Rollback](#rollback)), gives every key a number above `max(floor, now)` and the kit demotes every key. It
  also raises every key's epoch, so the projector re-projects documents it projected under the lost pointer, or that
  the older build's projector, which has no guard, projected with a value read under an old type as current. With neither a pointer nor a floor the save cannot tell a lost scope from a new one and treats it as new:
  every key starts at `type_gen` 0, so when both were lost while the records stay (the config store wiped and the floor's
  sync point deleted by hand), old values read as current until their key is retyped. Delete a connector's records with
  the connector, never its floor alone. A floor read or write the store did not serve fails the save, with one
  exception: a save over a pointer with a count that publishes that same count (a visibility change such as a field
  made staff-only, or a save that changes nothing). It issues no number, so the floor decides nothing in it. A read the
  store did not serve is logged (`attribute_catalog.type_gen_floor_unread`) and the save goes on without raising the
  floor; a floor read as missing or below the count is still raised, and a write the store did not serve is logged
  (`attribute_catalog.type_gen_floor_unraised`) and the save goes on too. The gap was there before the save and stays
  after it; failing would only keep a field made staff-only open (a restriction's only write is that save), or make a
  run whose fields did not change fail its register and restrict every field. A save that publishes a higher count
  (a retype, a joined key, a lost history) fails when the floor cannot be read or raised. Every save tries the raise,
  so a floor lost on its own is put back by the next save the store serves. Every connector in `CLAIM_WRITING_CONNECTORS`
  registers and restricts with the floor (`test_type_gen_floor_writers.py`). A listing that remembers what its records
  were read as names the generation too (Linear's whole-read mark), and a connector that only re-reads changed records
  owes a full re-read before a save retypes its keys (`AttributeKit.register`'s `before_retype`). The owe is stored in
  the connector's own sync points before the save, so a run cut off after it still owes the read, and a failed write
  fails the save; it is cleared only once the listing completes. It covers only the scopes holding a retyped key where
  the connector can tell: Linear owes every team; Jira Cloud every project (a token in `attributes_reread`, met by the
  project checkpoint after a listing with no lower bound that reaches every stored issue, those the date filters now
  leave out included, and after the issues it could not write are saved to retry; a retry builds an issue again even
  when Jira reports it unchanged); GitHub each retyped repository
  (`labels_reread_owed` in its issues checkpoint, met by the first sweep of a run that reads the labels, which drops
  the watermark and saved place; under a Modified window the sweep starts at the window, so issues stored before it
  are not read again and the repository stays out of coverage); Notion each data source holding a retyped property (its rows listed through Query a
  data source and stamped with the version of that answer; a query capped at its result limit, or with more pages it
  cannot reach, leaves it owed). Coverage may
  be met over several runs: a Jira project that met the token with nothing left to retry, and a GitHub repository
  marked `labels_listed_whole`, count as read in full. The values passes past chunk 1 still need every record read in
  one run. Zendesk's owed-coverage check reads every ticket while a key is `building`. `test_retype_reread_writers.py`
  holds every member of `CLAIM_WRITING_CONNECTORS` to one of the two.
- **A value not read whole is unknown.** A value the source holds that could not be read whole is stored as the
  unreadable marker `{"$unreadable": <reason>}` (`claims.unreadable`; a cut list, a list longer than
  `claims.MAX_STORED_VALUES`, a group, a failed read, an incomplete computation), never left out (which reads as empty)
  and never stored in part. `resolver.resolve` answers it unknown for every type and cardinality, and so is a list
  holding an item that is not a value of the key's type or longer than the bound; the projection lists the key in
  `attr_unknown` and `rv_unknown`, the record query counts it apart for `in`, `missing` and group by, and the store-side
  prune keeps a record holding one.
- **An org being erased gets no write.** `principal_lifecycle/org_state.org_erasable` (node gone, or `isActive` false) is
  the one predicate. The projector skips such an org and reads it again right before every index, tombstone and `rv`
  write (each connector's tombstones too); erasable or unreadable ends the page unfinished. While a projector serves
  readers, the org erase answers `busy`/`projector` for `ORG_PURGE_PROJECTOR_QUIESCE_S` before it deletes vectors, so a
  write already sent lands first, and it removes the projector's state again right before it answers `done`.
- **The deletion checkpoint settles.** A log row's time is taken in the deleting statement and the row shows at commit,
  so a row stamped earlier can appear after a later one was read. `run_deletions` reads the store's clock
  (`store_time()`) first and never moves the checkpoint past it less `DELETION_SETTLE_MS` (the feed's overlap). Rows
  above that are applied at once and read again next run, skipped through the rows the process applied; connector and
  org rows are remembered in the saved state, so a replay purges once. No store clock, no deletion applied. The bound
  holds only while every stamped graph write commits within the settle; a server-side limit per store is still owed.
- **A repair is the last write.** There is no lease, so two replicas can write one connector. A page reads the
  connector's three catalog scopes (its own, `*`, `@org`; `load_scopes`, never the whole org) right before its index
  write as well as after it, and rebuilds when they moved. Every writer stops a call that runs past
  `PROJECTOR_PAGE_WRITE_DEADLINE_S` (60 s; `WriterCapabilities.write_deadline_s`: pgvector bounds each statement and
  the commit's lock wait, OpenSearch the bulk request) and answers it unproven; the projector bounds its `rv` write the
  same way. A replica that sees a key's epoch move marks the key stale at once, keeps running the feed, and starts the
  repair only `CATALOG_SETTLE_S` (180 s) later on its own monotonic clock, so a page another replica checked before the
  change has landed or been dropped first. A restart waits again. Putting catalog generations in the fence was
  rejected: every catalog change would rewrite every document of the connector on every store.
- **A scope that cannot be read stops only what depends on it.** `run_org` reads the org's catalog once per round,
  each scope once (`load_by_scope`), and hands each connector its view. A connector's own scope, `*` and `@org` must
  be readable (`CatalogUnreadable` fails that connector's run, so an unreadable `*` or `@org` stops every connector).
  Another connector's unreadable scope is left out and logged once per run (`record_index.project.scope_unreadable`,
  WARNING, with the count): a record that moved in from that connector projects without its keys, as keys with no
  definition, and no coverage of this connector names them. A read the store did not serve, on a scope's
  attribute keys or its seal, raises the store's error, never `CatalogUnreadable`, and still fails the round: an outage
  is not an unreadable scope. `CatalogUnreadable` is only content the store served that cannot be trusted (rolled
  back, a malformed pointer or page, missing pages). When the scope heals nothing is
  repaired at once: the record's next change or the connector's next pass writes it, as for any other connector's
  epoch move.
- **A trimmed log is a gap, not a loss.** The trimmer (`connectors/services/deletion_log_trim.py`) removes rows by age.
  Before its first delete in an org it raises `PROJECTOR_ROOT/<org>/deletionLogTrimmedBefore` by compare-and-set, never
  lower; a horizon it cannot store trims nothing. When the horizon is above the projector's checkpoint and the index
  holds documents of the org, the projector logs `record_index.project.deletion_gap` and sweeps the org's documents
  (`writer.versions(org, None)`, resumable by cursor), tombstoning each whose record the graph no longer has; the
  checkpoint moves to the horizon only when the sweep ends (the horizon as it is then: a row trimmed during the sweep
  is a week old, so its record was gone before the sweep began). The horizon is read again after the log: a rise above
  where the read began means rows were trimmed under the reader, which is a gap too. A reader must not treat an org
  with a `gap` as exact.

## Rollback

The catalog's v1 layout was written only by untagged main builds: from `c2c731c50c` (#6912, `V1_FIRST_COMMIT`), which
no release tag holds (v1.3.0 and older run no catalog code), to the merge commit of #8881, which sealed it (the first commit
whose `catalog_store.py` defines `V1_SEAL`: `git log -S V1_SEAL -- backend/python/app/modules/attributes/catalog_store.py`).
`V1_LAST_WRITER` (`812fa1e006`) is the last commit that changed how those builds write v1 pages. A build in that window
is not a rollback target. The rollback floor is the first release tag that holds the seal; the v1 read, the seal,
`v1_sealed`, the frozen v1 fixture and the two constants go in the next release tag that holds the catalog. The release
owner names both tags when they are cut, this section and their changelogs are updated with them, and the removal is
opened only after the floor tag is published. An install that ran a build from the window, test and staging installs
included, runs a build with the seal and syncs every connector that registers attributes before it takes the removal tag.

What happens if a build from the window runs anyway (`app/modules/attributes/catalog_store.py`):

- Each v2 save leaves one key in the scope's v1 directory, the seal `<scope>/v2` = `{"v": 2, "seal": "<token>"}`
  (`V1_SEAL`, `V1_SEAL_VERSION`), with a random token (`secrets.token_hex(8)`) made for each create call and never reused.
  The sealer then reads the seal back and marks the pointer's `v1_sealed` with the token it read, never one it did not
  read: its create is a no-op when another sealer's seal is already there, and that seal is adopted. A save that
  publishes over a sealed scope it found clean carries the pointer's token. A v1-only build reads the seal as no
  definitions (it is a mapping, not a list of rows), so it sees an empty scope until its own sync rewrites v1: closed,
  never stale.
- Its own save of the scope deletes the seal (it deletes every key that is not one of its pages, even when nothing
  changed). A scope is read as rolled back when its pointer is sealed and either the directory is not exactly the seal
  or the seal's token is not the pointer's. The token closes a race the listing alone missed: a sealer that paused
  before its create can put a seal back after a v1-only save deleted the marked one, but only with another token. On
  every read of a sealed scope this costs one directory listing and one uncached read of the seal, beside the pointer
  read, the same on every store; a seal read the store did not serve raises the store's error (never
  `CatalogUnreadable`, never read as clean), so an outage on the seal fails the read whole. A
  `v1_sealed` that is not a string (`true`, which an earlier build of this change wrote) or a seal with no token reads as
  rolled back, never as a malformed pointer, so the next save heals it. On detection `load_scope` raises
  `CatalogRolledBack` (a `CatalogUnreadable`) until that connector's next save. The stale generation is not served: a
  field the older build's sync narrowed would reopen. An unreadable scope stops only what depends on it: `describe`
  answers from the scopes it could read and adds "Attributes of <source> could not be read" for each unreadable scope
  among the asker's sources (`*` and `@org` are everyone's), never "no such attribute" for a name it could not look up;
  the projector rules are under "A scope that cannot be read". `describe` reads through a per-process cache of the
  org's catalog (`CatalogCache`, `CATALOG_CACHE_SECONDS`, 60 s): a process that loaded the catalog before the v1 write
  answers from it until the entry expires, as it does after any catalog change, and then names the scope as not read.
  That bound holds only for the names-and-types lookup `describe` prints (label, type and key, never values or access);
  a read that gates values on a definition reads through `load_scope` or `load_scopes`, which check the seal on every
  call, so it sees a rollback in the same question.
- The next v2 save logs `attribute_catalog.v1_write_after_v2` (WARNING; `target_org_id`, `scope`, `pages`), publishes a
  new generation even when its definitions did not change, sets every key's epoch one above the highest epoch and floor
  of the old generation (documents may carry shapes no generation recorded), deletes only the v1 pages it read before
  its swap, each only if unchanged, and puts the seal back: a seal still there is adopted and its token marked, one with
  no token is replaced. A page written after it read the directory stays, and the read or save after it finds it.
- A crash between the swap and the seal leaves the pointer unsealed and the scope readable; the next save seals it. A
  healing save instead publishes its pointer with the mark the v1 write broke and replaces it only once its seal is in,
  so one that dies before then leaves the scope refused, not readable as a scope never sealed: a v1 write in that gap
  is still detected, and the next save heals it with another epoch raise. A
  pointer with v1 pages and no seal (what a build from `V1_LAST_WRITER` on leaves) is not a rollback: the next save,
  changed or not, seals it.

A build from before the type generation guard keeps the v2 layout and the seal, so the rollback check does not see its
saves. It saves no `type_gen` on a row or the pointer, so while it runs every key reads at 0 and the guard is off: a
record whose values were read before a retype reads as current for that key, on that build. This matters only while
a connector writes attribute values (`SOURCE_ATTRIBUTE_WRITERS`). Rolling forward, the next save of a claim-writing connector
finds its floor under a pointer with no count, gives every key a new number above the floor, raises every key's epoch (the
older build's projector may have projected a value read under an old type as current, and `type_gen` is not part of
the shape the projector compares) and demotes every key, so every value read before is unknown until read again. On
the graph path that holds from the save on (`values_pass.connector_stale` compares stamps with the saved number at
read time). The save does not rewrite stored projections: the projector sees the moved epochs and projects the scope's
documents and nodes again later, page by page, and until it reaches a document that document keeps what the older
build's projector wrote. Between the roll forward and that connector's next save the keys still read at 0: a reader
has no floor to consult. That lasts until a register of that connector saves, which has no time bound: a connector
synced only by hand saves when someone starts a sync, and a register that fails saves nothing. Operator step: do not roll back past the guard while a retyped key
is still `building`, and empty `SOURCE_ATTRIBUTE_WRITERS` and turn off `ATTR_REV_WRITE` before rolling back, as for stored
chunks and likewise only while the record-index projector has never run, so the older build writes no value it cannot
stamp. Values read before the rollback still read as current on the
older build until the roll forward.

Known limits: the seal sees definition writes, not the document writes of an older pod in a mixed fleet; a sealed scope
whose connector never syncs again stays unreadable until it is synced or removed; that connector's projection waits with
it (a `*` or `@org` scope stops every connector's), and every other connector goes on. A v1-only save of an empty scope
that lands before the pointer is first marked leaves no page and no trace, so nothing detects it.

## Guarantees and their tests

- **A field among thousands.** Catalog search ranks an exact label first, then label words, then field id, aliases and
  description, and returns at most 10 matches.
- **Same name, two sources.** Keys are scoped by connector instance (`<connector id>/<field id>`), so two Jira sites with a
  "Story points" field give two entries, each labelled with its source and never merged.
- **No access, no field.** A lookup sees only attributes of connectors the asker reads, or pack attributes, whose values
  live on those records. Restricted attributes are never indexed or shown.
- **No access, no record.** Documents carry the scope fields vector points carry; every read takes a `ScopeFilter`, and a
  record that cannot be stamped exactly is written `legacy`, which no filter admits. A re-share rewrites no document.
- **A write still applying.** Only `completed` advances the backfill checkpoint; a page answered `wait_timeout` is written
  again on the next run.
- **An interrupted backfill.** The checkpoint moves after each completed page, per connector; `--max-pages` bounds a run.
- **A store without a record index.** `IVectorDBService.record_index()` returns None and queries keep the graph path.

| Guarantee | Test |
| --- | --- |
| Lookup finds a custom field by its label among 5,000 | `tests/unit/modules/record_index/test_catalog.py` |
| Backfill resumes after interruption, and a pending write is retried | `tests/unit/modules/record_index/test_access_and_backfill.py` |
| Index counts equal graph counts on the demo fixture | `tests/integration/record_index/test_qdrant_record_index.py` |
| No record or attribute visible without a grant or readable record; restricted fields excluded | catalog, document and integration tests |
| A store without a record index still constructs and returns None | `tests/unit/services/vector_db/test_record_index_stores.py` |
| Admitted, undecided and hidden partition every document; the store's sets equal the reference | `tests/unit/services/vector_db/test_scope_partition.py`, `tests/integration/vector_db/test_record_index_scope_qdrant.py` |
| Answers equal the graph's for every viewer, settled and at every step of a rewrite, back-fill, sync and insert | `tests/permissions/test_record_index_parity.py` (and on Qdrant, the integration file above) |
| An insert racing a structural change is stale, not wrong; a stale document is stamped by the sweep | `tests/unit/modules/record_index/test_access_and_backfill.py`, `test_record_index_parity.py` |
| Fenced, read-back stamping; a marker that does not land raises | `tests/permissions/test_record_index_scope_target.py` |
| Contract: the example meets it, supported majors are pinned with no clock read, alias collisions never drop a pack | `test_pack_contract.py`, `test_packs.py` |
| Contract 1.1: namespaced keys, relations through an access-checked view | `tests/unit/modules/attributes/test_pack_contract_1_1.py` |
| Index and graph evaluator decide every membership pair alike | `tests/unit/modules/attributes/test_canonical_parity.py` |
| The key grammar's golden table | `tests/unit/modules/attributes/test_keys.py` |
| v2 catalog: whole snapshots, swap races, GC, epochs, v1 fallback, unreadable rows raise | `tests/unit/modules/attributes/test_catalog_store_v2.py` |
| No save writes a v1 page; a v1-only write after v2 is read as a rollback and healed by the next save, on every KV store | `tests/support/catalog_seal_cases.py`, run by `tests/unit/modules/attributes/test_catalog_v1_seal.py`, `tests/integration/kv/test_catalog_seal_it.py`, `tests/integration/pg_runtime/test_catalog_seal_pg.py` |
| An unreadable catalog scope stops only what depends on it: the projector fails only the connectors whose own, `*` or `@org` scope it is, a store failure (on attribute keys or the seal) still fails the run, a round reads each scope once, and `describe` names the source it could not read | `test_projector.py`, `test_describe_lookup.py`, `tests/support/catalog_seal_cases.py` (every KV store) |
| Coverage overlay: marks survive a failed state save and a newer epoch's mark survives an older release | `tests/unit/modules/attributes/test_coverage.py`, `tests/unit/modules/record_index/test_projector.py` |
| Stored chunk placement; later chunks read in the background, promoted only after a finished pass of a complete sync; a stop, an outage, a quota stop, an unanswered id or a spent budget promotes nothing | `tests/unit/connectors/attributes/test_values_passes.py`, `tests/unit/connectors/sources/test_jira_cloud_claim_writes.py`, `tests/integration/graph_db/test_claim_writes_real_backends.py` |
| An unclaimed key of a stale chunk reads unknown | `tests/unit/modules/record_index/test_projection.py` |
| A value not read whole is the unreadable marker, unknown for `in`, `missing`, group by and the index, for every type and every adapter | `tests/unit/modules/attributes/test_unreadable_marker.py`, `tests/unit/connectors/attributes/test_kit_unreadable.py`, `conformance.py` (`unreadable_never_reads_empty`), `test_projection.py`, `tests/unit/modules/retrieval/test_record_query_attributes.py` |
| No projector write for an org being erased; the erase waits for the projector to quiesce | `test_projector.py`, `tests/unit/services/principal_lifecycle/test_org_purge.py` |
| A delete that commits after a later one is applied; a replayed purge runs once; no store clock, no deletion | `tests/unit/modules/record_index/test_projector.py` |
| A trimmed deletion is found as a gap and swept; the trim horizon is stored before the first delete and never lowered | `test_projector.py`, `tests/unit/connectors/services/test_deletion_log_trim.py` |
| A repair waits out pages checked before the change; a page rebuilds before writing when its catalog moved; a write past its deadline is unproven | `test_projector.py`, `tests/unit/modules/record_index/conformance.py` |
