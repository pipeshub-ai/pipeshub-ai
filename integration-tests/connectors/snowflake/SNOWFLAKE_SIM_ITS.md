# Snowflake connector against the Snowflake simulator: integration tests

The `snowflake_sim` suite (`snowflake_sim_test.py`; markers `snowflake_sim`, `database_sim`) runs the real PipesHub
stack against the connectors-simulator's Snowflake simulator (SQL API v2 of one generated account). The existing
`snowflake` suite needs a live account.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes, build the simulator image
(`docker build -t pipeshub/connectors-simulator:it .` in the connectors-simulator repository), then:

```bash
SIM_TLS_HOSTS=simorg-simacct.snowflakecomputing.com \
  deployment/docker-compose/integration/sharepoint-sim/make-certs.sh /tmp/snowflake-sim-tls
export SNOWFLAKE_SIM_TLS_DIR=/tmp/snowflake-sim-tls
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.snowflake-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/snowflake_sim.env; set +a
pytest -m snowflake_sim -v
```

The tests reset the simulator's account before each case. In CI it runs on shard `connectors-5` and alone through a dispatch of the integration
workflow (`connectors: snowflake_sim`). How a test decides: `connectors/sql_sim_world.py` (see
[POSTGRES_SIM_ITS.md](../postgres/POSTGRES_SIM_ITS.md#how-a-test-decides)).

## Cases

| Case | What it guards |
| --- | --- |
| ACC-001 | Fifteen people: creator only; two people and a team; everyone; taken back; after a full sync |
| ACC-002 | Records follow the user and role's grants: the reader role and an admin role |
| ACC-003 | A stage file can be opened (strict xfail) |
| SYNC-001 | Three batches of changes: rows, columns, renames, drops, creates, views, ownership, grants, stage files |
| SYNC-002 | Full resync: same ids, new objects picked up, gone ones removed |
| SYNC-003 | An expired token fails the sync and keeps what is stored |
| SYNC-004 | Two 429s are retried; a lasting 503 fails the sync and keeps what is stored |
| FLT-001 | Databases, schemas, tables, views, stages and files filters |
| FLT-002 | Changing a filter on a running connector: excluded go, included arrive, all still open |
| IDX-001 | Manual indexing leaves records unindexed until asked for one |
| IDX-002 | Tables, views or stage files indexing off syncs without indexing them |
| CON-001 | Odd names, view definitions, secure views, row limit |

All ids are `TC-SFSIM-...` in the code. While ACC-003 stands, the other tests do not count a refused stage file as a
difference.

## Not covered

Restore (UNDROP is not modelled), streaming a file's bytes (no file opens, ACC-003), key-pair and OAuth sign-in.
