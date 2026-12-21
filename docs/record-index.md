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
finish while an old process still moves records without marking the connector stale, and those stamps stay stale after the
rollout ends: switching a connector to `scopes` does not by itself start a new pass. While the filter mode is `legacy` (the
default), nothing reads the stamps and this costs nothing. Before you turn on scoped reads, for a connector or the deployment:

1. Wait until the rollout has finished and no pod of the previous release is running. Do not set `ACL_FILTER_MODE=scopes` in
   the same upgrade that brings this release.
2. Set `ACL_SCOPE_GENERATION` above the current generation and restart the services. Every stamp of an older generation is
   stale, so each connector is served legacy until the sweep has finished a new pass for it.
3. Then switch to `scopes`.

If you switched before doing step 2, do it now: until then a stamp left stale by the rollout can leave a readable record out of
scoped results. Scoped search still checks every hit against the graph, so a stale stamp costs recall, never access.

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

`app/modules/record_index/catalog.py`. A definition has a key, label, type (keyword, number, date), source, origin
(`connector` or `pack:<name>`), description, aliases and visibility (`record`, or `restricted` for per-user field security,
never indexed until field grants exist). Persisted per org and scope under `/services/recordIndex/catalog/<org>/<scope>/`
through `ConfigurationService`, as pages of 500 definitions in key order (`CATALOG_PAGE_SIZE`): a page stays near 150 KB, so a
source with thousands of fields fits every key-value store, etcd's 1.5 MiB request limit included. A sync writes only the pages
that changed and deletes the pages past the new last one; one whose fields did not change writes nothing.

The pages of one scope are not written together. While a save of a scope over 500 fields is between two page writes, a
field added or removed before the last page moves definitions across a page boundary, so a reader in that window may miss
one (or see one twice, which the catalog's keys absorb). That costs one describe during that sync, and the next read sees
every definition. Follow-up, due when attributes become filters and a missed definition would change an answer:
write each save as a new generation of pages, then flip one pointer key that readers follow, and delete the old generation
after it, so every reader sees one whole snapshot. Until then the window is left as it is: the pointer would add a read to
every describe and a sweep for generations a crash leaves behind, on stores with no multi-key transaction.

The model never sees a listing. `find_records` `describe` with a name that is not a declared field looks it up: at most 10
matches, only from connectors the asker reads, each labelled with its source.

## Backfill

`python -m app.scripts.record_index_backfill --org ORG --connector APP [--restart] [--max-pages N]`

It refuses, with exit code 1 and one line saying why, when the vector store has no record index or the graph store does
not serve record query rows (PostgreSQL today).

Pages a connector's records by key; per page reads record documents, record query rows and access; writes documents and
deletes those of deleted records. The checkpoint (`/services/recordIndex/backfill/<org>/<connector>`) moves only after the
index reports both writes `completed`. A checkpoint that cannot be read stops the run instead of starting it over. Run it in
the indexing service's environment: with key-value access enforced (`PG_KV_ACCESS`, the default) the indexing role reads
the catalog and reads and writes the checkpoints, and the connectors role writes the catalog (`platform_0019`,
`backend/db/README.md`).

It runs only when an operator runs it, on purpose: nothing reads the index yet, so a background build would take CPU,
store and graph time from a first sync and its basic indexing and give a user nothing for it. The change that first reads
the index must first make the build automatic: a background job in the indexing service, paged and resumable like
this one, that yields to indexing work as the entity index rebuild does (`LoopShare`); and a sweep that deletes the
document of a record removed from the graph, which a page never meets. Until a connector's build is complete, its queries
keep the graph path.

## Sources

Any record can carry its source's own fields: `Record.source_attributes`, stored on the record as `sourceAttributes` (JSON
text every graph store holds, keyed by catalog key) and returned in record query rows. The record schema accepts the field
from this release, and records are written with it from the next (`entities.SOURCE_ATTRIBUTES_WRITE`): a schema change is
expand-then-contract, so a process of the previous release never meets a record field it would refuse. A connector that adds an adapter for its
custom fields does three things:

1. registers each field in the catalog (`ConfigCatalogStore.save_scope`) under its own connector id;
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

Jira Data Center and the other sources (Linear, GitHub, Salesforce) register no custom fields: each needs its own adapter
and field-list read, like Jira Cloud's.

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
