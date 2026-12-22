# Synthetic world generator

Builds one organisation's world on PostgreSQL for scale, performance and permission tests: records, users, nested groups,
connectors, record groups, grants, knowledge-base and folder hierarchies, code graphs and vectors. It writes through the
product's own write paths (`batch_upsert_nodes`, `batch_create_edges`, `batch_upsert_node_relations`, `upsert_points`), so
the rows are the ones the services write. The same seed always gives the same world, from a few hundred records in CI to
10 million on a big host.

```text
WorldSpec ──build──▶ stores (graph + vectors)
    │                    │
    └──────────▶ Manifest ◀──verify── check_access on the sampled pairs
                 counts, measured shape, oracle facts, sha256
```

## What a world looks like

`world.py` holds the whole description. `Shape` declares the distributions and `tests/unit/worldgen/test_worldgen_shape.py`
holds a generated world to them.

| Aspect | Default |
| --- | --- |
| Connector mix | drive 35 %, wiki 25 %, ticket 25 %, code 10 %, plus knowledge bases at 5 % on top. Group 0 of each kind is one very large drive, space or project. |
| Hierarchy | drive folders up to depth 8, wiki pages up to 8 (attachments one below), Jira-like epic → story → subtask (depth 3), KB folders up to 4. Fan-out is heavy-tailed. |
| Principals | users = records / 500, from 100 to 3,000; groups = users / 10, in three tiers. Every 10th user is in one leaf group only. |
| Sharing | every 50th record group is shared with the whole org, the rest with 1-3 groups. About 7.5 % of records carry 1-3 direct grants. Drive folders and files have inheritance breaks, and 3 % of wiki pages are RESTRICTED. |
| Trash | every 50th connector record is deleted (2 %), in delete batches of 500 |
| Vectors | 11.6 points per indexed record on average, 1,024 dimensions, 20 sparse terms per point. The vectors are unit-normalised noise: latency, size and index behaviour mean something here, nearest-neighbour recall does not. |

## Running it

From `backend/python`, against a migrated database (`scripts/prepare_pg_test_db.sh` makes one and prints its variables):

```bash
eval "$(PG_ADMIN_URL=postgresql://postgres@127.0.0.1:5432/postgres ../../scripts/prepare_pg_test_db.sh pipeshub_world)"
export PGVECTOR_DSN=$PG_TEST_INDEXING_URL PGVECTOR_JOBS_DSN=$PG_TEST_JOBS_URL PGVECTOR_POOLER=none PGVECTOR_PLACEMENT=none

python -m tests.worldgen plan   --records 100000 --seed 7 --out /tmp/w     # no database: the manifest only
python -m tests.worldgen build  --records 100000 --seed 7 --workers 4 --out /tmp/w
python -m tests.worldgen verify --manifest /tmp/w/manifest.json            # exit 3 on any over- or under-admit
```

- **Database.** Use a test database only. The graph is written with the connectors login (`PG_CORE_URL`, `PG_POOLER`). The
  vectors use the pgvector settings the services read (`PGVECTOR_*`). With `PGVECTOR_PLACEMENT=own_leaf`, the default, run the
  placement worker from `backend/`, or the first vector write times out. It runs on the migrate and jobs logins, which
  `prepare_pg_test_db.sh` prints under other names:
  `PG_MIGRATE_URL="$PG_TEST_MIGRATE_URL" PG_JOBS_URL="$PG_TEST_JOBS_URL" python -m db.maintain placement --watch 0.5`.
- **Seed.** Without `--seed`, a random seed is picked and recorded in the manifest. Pin the seed to compare runs; let it vary
  in nightly runs so different worlds get tested.
- **Size.** `--records` sets the size. At 10M records use `--points-per-record 3`, which keeps the points near 30M, or
  `--no-vectors`. Each worker is a process with its own pool of 4 connections.
- **Resume.** `build` appends every finished chunk to `progress.jsonl`. `--resume` reads the spec from that file, ignoring
  the size flags, and writes only the missing chunks. Every write is an upsert, so a chunk cut short is written again.
- **Shared host.** `--capacity-cmd CMD` holds back new chunks while `CMD` exits non-zero.
- **Outputs.** `build` writes `stats.json` (rows, points, wall time) next to the manifest. Index builds, `ANALYZE` and the
  measurements themselves are left to the benchmark that uses the world.

## The manifest

`manifest.json` depends only on the spec, so `plan` and `build` produce the same `sha256` for the same spec. It holds:

- `counts`: records, indexed records, points, graph rows sent (the store merges duplicate edges, so it may hold a few fewer),
  users, groups, apps, record groups, breaks, restricted pages, deleted records, folders and ACL records.
- `shape`: the share of each kind, the depth histogram, the largest fan-outs, and the org-wide and private record groups.
- `viewers`: 12 restricted and 12 ordinary users, each with the record groups it reads.
- `access`: about 600 sampled records from 12 chunks, about 40 % of them the interesting shapes (breaks, restricted pages,
  ACLs, deleted records, deep or folder records). For each viewer, the records that the reference model of the read rule,
  `tests/permissions/oracle.py`, admits. It is fed the same rows the loader writes. `foreign_org` is an org id no world is
  built under.
- `chunks`: per chunk, its counts, shape and the sha256 of its rows. Vector values are not hashed, only the point plan.

`verify` asks the store's `check_access` about every sampled viewer x record pair: 3 viewers in 4 with the precomputed
gate, 1 in 4 without. It reports `over_admit` (the store admits what the oracle denies: an over-share), `under_admit` (recall
loss), and `isolation.admitted`, the records a caller bound to `foreign_org` was given. All three must be 0.

## As a library

```python
from tests.worldgen import Stores, WorldSpec, build, verify, passed

m = await build(WorldSpec(records=5000, seed=3, org_id=org), Stores(graph_provider, vector_service))
assert passed(await verify(m, graph_provider))
```

`WorldSpec` names one org. A wrapper that wants several worlds builds one spec per world, each with its own `org_id`
and size, and gets one manifest per world. `Stores(None)` plans without writing.

## Tests

| Test | Where it runs |
| --- | --- |
| `tests/unit/worldgen/test_worldgen_determinism.py`: same seed, same sha256, across interpreter hash seeds; any change to the spec changes it | unit shards |
| `tests/unit/worldgen/test_worldgen_shape.py`: a 40,000-record world holds the declared distributions | unit shards |
| `tests/integration/graph_db/postgres/test_worldgen_pg.py`: a 1,500-record world built into PostgreSQL with vectors. The stored counts match the manifest, `verify` passes, and tampered facts fail it | `pg-runtime.yml`, PostgreSQL 17 and 18 (`WORLDGEN_SEED`, `WORLDGEN_RECORDS` override) |
