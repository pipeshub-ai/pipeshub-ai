# Record filters: the engine and its kinds

A record-level filter keeps a search to records that pass a predicate on the record itself: today the people filter
(`filters.people`, "records Priya wrote"). The engine (`engine.py`) finds the matches filter first, from the filter's
own index, instead of enumerating everything the reader may read. A filter kind (`kinds.py`) is one clause of such a
filter. This file is the guide to adding a kind.

The engine is the only way a search under people is answered. Where the store's indexes for it are not ready
(`IGraphDBProvider.record_filter_indexes_ready`) no kind can page, so the reader's readable walk drives with no ceiling:
the enumeration, inside the engine, under the same decision. A search on a caller's behalf is bounded by the caller's own
readable copies (`EngineInput.caller_copies`).

## The rules every kind and the engine keep

1. **Deleted-world equality.** A search's whole answer (hits, order, counts, message, status, notices) equals the answer
   for the same world with every record the reader cannot read deleted, in the reader's org and in every other org.
   Only response time may differ. A deadline that passes is timing: the search answers the generic timed-out error,
   never a partial answer.
2. **Decided by readable copies only.** Several records can share a virtual record id (copies of one content). A virtual
   record id is decided by the smallest record id among its copies that pass the enumeration's own conditions (live,
   indexed, not a placeholder, not internal, the metadata filters, the search's dates, a Collection's uploads only), lie
   in the search's connectors, pass every kind, and that the reader may read (`check_access`: `node_ids_in_scope` minus
   placeholders). A copy the reader cannot read never decides anything.
3. **Outcomes read readable matches only.** "Too broad" (`RECORD_FILTER_K`, default 10,000) counts readable matches.
   `_over_k` in `engine.py` is the only place the size of the matches decides an outcome.
4. **Bounded work per request.** No list sent to a store grows past `RECORD_FILTER_PAGE` (default 1,000): candidate
   pages, the vrids of a copies read, the node ids of an access check, and the access context (Neo4j tests a grant from
   the node, PostgreSQL reads grants per node). Memory is bounded by the page, the matches (at most K) and the memo
   (`RECORD_FILTER_MEMO_MAX`). Nothing reads the org's whole record set, and the reader's readable set is read only up to the estimate ceiling (the reader driver's walk).
5. **Org scope.** Every read is for the request's org, taken from the token, never from the request body. A kind
   never lists or admits another org's record.
6. **Fail closed.** A failed read raises; the search answers `PERMISSION_CHECK_UNAVAILABLE`, never an empty result.
   A reader with no graph identity is unavailable too, never "no access".

## How a search runs

1. Each kind gives a bounded **estimate** (it may count hidden records: it only picks the driver).
2. The kind with the smallest estimate **drives**: its **pages** list candidate `(record id, vrid)` pairs in a keyset
   behind an opaque cursor. When every kind's estimate reaches `RECORD_FILTER_ESTIMATE_CEILING` (default 50,000), the
   **reader drives** instead: `IGraphDBProvider.record_filter_readable` lists the vrids of the records the reader may
   read in the search's connectors (the copies enumeration, each walk cut a row past the ceiling). A walk past the
   ceiling leaves the kind driving, and such a search may time out. Either driver lists every vrid a readable copy can
   decide, so the driver changes the work, never the answer. `RECORD_FILTER_DRIVER=kind|reader` forces one (reader only
   when its walk is complete); a kind never needs to know which one ran.
3. For each new vrid the engine reads its copies in `(vrid, id)` pages (`IGraphDBProvider.get_vrid_copies`), keeps
   those in the search's connectors, asks every kind's **matching** for them (AND across kinds), and checks the rest
   for the reader in batches.
4. Past K readable matches: too broad. At the deadline: timed out.

A kind ORs its own values (any of the people in a clause, any of a label's values). Kinds are ANDed.

## Adding a kind

1. **The kind class.** Add a class to `kinds.py` with `name`, `rank` (breaks estimate ties), and three reads:
   - `estimate(graph, org_id, connectors, *, ceiling) -> int`: a count up to `ceiling` from the kind's index.
   - `pages(graph, org_id, connectors, *, size)`: an async iterator of pages of `(record id, vrid)`. A page may hold
     records the reader cannot read and records `matching` rejects. Across all pages no matching record of the org may
     be left out.
   - `matching(graph, org_id, record_ids) -> set[str]`: the predicate on each record of a bounded list, read from that
     record alone (its own fields and edges, and the record groups and connector above it), never from another copy
     of the same content nor from a record above it (a folder record has its own permissions: a value on a hidden one
     would make a readable child match only where that folder exists).
   Add the class to `RECORD_FILTER_KINDS`. A kind holds no caps, refusals or messages: those are the engine's.
2. **The store reads.** If the kind reads the graph, add its reads to `IGraphDBProvider` and implement them on Neo4j,
   ArangoDB and PostgreSQL (root `AGENTS.md`, "A graph change covers every graph store"). The spec it sends goes in
   `app/services/graph_db/common/record_filter_spec.py`.
3. **The indexes.** Pages must read an index keyed by the kind's value, then the record id, so a page reads past its
   cursor: PostgreSQL as an online migration under `backend/db/versions/graph/` (`ONLINE_INDEXES`, a partial index led
   by `org_id`), ArangoDB as a background index (`common/record_filter_indexes.py`), Neo4j as an index or a windowed
   expansion from the value's node. Extend `record_filter_indexes_ready` on each store, so a store stays on the
   enumeration until they are built.
4. **Wire it.** Build the kind from the request where `retrieval_service._engine_scope` builds the people kinds.
   Route and gateway validation, the OpenAPI `Filters` schema and the UI are separate changes.

A membership-style kind (a value on a connector, folder or record, inherited down the parent chain, any of several
values) fits this shape: its pages read the records under each node that carries a value, and `matching` reads each
record's own chain. `tests/support/membership_kind.py` is such a kind, kept in the tests, and passes the tests below
with no change to the engine.

## Required tests

- **Contract (I1-I4).** Add the kind to `KIND_COMBOS` in
  `tests/integration/graph_db/record_filter_oracle_support.py` (how to build it for a world, and its model
  predicate). `test_every_kind_keeps_the_kind_contract` then checks, on Neo4j, ArangoDB and PostgreSQL: `matching` is
  the model on each record and is unchanged when the other copies are deleted (I1); the pages list every matching
  record (I2); nothing of another org is listed or admitted (I3); the estimate stays under its ceiling (I4). A kind in
  `RECORD_FILTER_KINDS` without a combo fails at import.
- **Outcome state (I5).** `test_every_registered_kind_holds_no_outcome_state`
  (`tests/unit/modules/retrieval/test_record_filter_engine.py`) runs over the registry.
- **Oracle.** `test_every_kind_alone_and_anded_equals_the_deleted_world_and_the_model` runs every combo, alone and
  ANDed with people, on generated worlds (hidden records 100 to 1, copies shared across readable and hidden records and
  across orgs, matches below, at and above K) and their deleted twins, on all three stores.
- **Both drivers.** `test_both_drivers_give_the_same_full_answer` and
  `test_every_kind_driven_from_the_reader_equals_the_deleted_world` (`test_record_filter_driver_real_backends.py`,
  `postgres/test_record_filter_driver.py`) run the registry's combos and three seed families under both drivers on the
  three stores, so a new kind is checked under the reader driver too with no more wiring.
- **Engine bounds.** The unit tests in `test_record_filter_engine.py` cover the decider, K, the deadline, the bound on
  every list sent to a store and the memo across filter sets. A kind with its own reads adds a unit test that its
  `matching` is called with at most a page.

## Required bench cells

Run the bench drivers at 100k and 1M records per store (Neo4j, ArangoDB, PostgreSQL), old path and engine, and record
p50/p95 latency and peak memory:

- the kind's selective value (about 100 matches) with the reader's readable share at 0.01 and 0.001;
- a hot value (one value on about 1M records);
- the kind ANDed with people.

For a fixed selectivity, latency and peak memory must not grow with the org's size.
