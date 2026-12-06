# PostgreSQL connector against the PostgreSQL simulator: integration tests

The `postgres_sim` suite (`postgres_sim_test.py`; markers `postgres_sim`, `database_sim`) runs the real PipesHub stack
against the connectors-simulator's PostgreSQL simulator, which fills and changes a real PostgreSQL server from a seeded
model and says what each role's sync must hold. The existing `postgres` suite keeps running against `postgres-source`.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes, build the simulator image
(`docker build -t pipeshub/connectors-simulator:it .` in the connectors-simulator repository), then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.postgres-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/postgres_sim.env; set +a
pytest -m postgres_sim -v
```

In CI it runs on shard `connectors-5` and alone through a dispatch (`connectors: postgres_sim`).

## How a test decides

`connectors/sql_sim_world.py`: after a sync, the records and record groups must be exactly what the simulator's oracle
says the connector's role may see, and each probed person must open exactly what the connector is given to them. The
SQL connectors write no per-object permissions: where the stack manages who may use a connector, it is its creator's
until shared; elsewhere a team connector is every member's. Fifteen people are probed in the access test.

## Cases

| Case | What it guards |
| --- | --- |
| ACC-001 | Fifteen people: creator only; two people and a team; everyone; taken back; after a full sync |
| ACC-002 | The records follow the sync role's privileges: the whole catalog, a person's own login role, a role that may not sign in |
| SYNC-001 | Rows inserted, updated, deleted, truncated: new revision, same record id, content as row security shows it |
| SYNC-002 | Column added, dropped, renamed; table renamed, moved, dropped, created; schema created |
| SYNC-003 | SELECT revoked and granted: records go and stop opening, and come back |
| SYNC-004 | Full resync: same ids, a new table picked up, a dropped one gone |
| SYNC-005 | Incremental holds what full holds (strict xfail) |
| SYNC-006 | A refused sign-in changes nothing stored |
| FLT-001 | Schemas and tables filters, `in` and `not_in`, and the filter options |
| FLT-002 | Changing a filter on a running connector: excluded go, included arrive, all still open |
| IDX-001 | Manual indexing leaves records unindexed until asked for one |
| IDX-002 | "Index Tables" off syncs without indexing; on, tables are queued |
| CON-001 | Every column type, 400 columns, 8 MiB of rows, empty and all-NULL tables, row security, column privileges, row limit |
| CON-002 | A table with no columns opens (strict xfail) |

All ids are `TC-PGSIM-...` in the code.

## Not covered

Restore (PostgreSQL has none), rate limits and token expiry (a database protocol has neither), a standby server,
statement timeouts, and sharing a personal connector (a personal one refuses private addresses).
