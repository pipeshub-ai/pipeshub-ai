# Object storage connectors against the connectors-simulator

Three suites share this folder: `gcs_sim`, `azure_blob_sim` and `azure_files_sim`. They run a PipesHub stack against
the [connectors-simulator](https://github.com/pipeshub-ai/connectors-simulator), which gives what a live account cannot
give on demand: containers a test owns, grants it can take away, throttling and 5xx answers, listings cut off half-way,
credentials that expire. The live `gcs`, `azure_blob` and `azure_files` suites stay as they are.

- `world.py`: the connector, the probed people, and the comparison of PipesHub with the simulator's oracle.
- `cases.py`: the cases all three share.
- `../<connector>/sim_source.py` and `../<connector>/*_sim_test.py`: what differs, and the known bugs (strict xfail).

## Running one

Set up the integration suite as [integration-tests/README.md](../../README.md) describes, then:

```bash
cd deployment/docker-compose
export AZURE_FILES_SIM_TLS_DIR=/tmp/azure-files-sim-tls   # Azure Files only
./integration/azure-files-sim/make-certs.sh "$AZURE_FILES_SIM_TLS_DIR"   # Azure Files only
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.<gcs|azure-blob|azure-files>-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/<gcs|azure_blob|azure_files>_sim.env; set +a
pytest -m <gcs_sim|azure_blob_sim|azure_files_sim> -v
```

The simulator image (`pipeshub/connectors-simulator:it`) is `docker build` of the connectors-simulator repository; the
`gcs_sim` suite needs a commit with the `put_bucket` op. Run one suite at a time against a stack: the people they make
are shared, and a GCS run can keep the connector service from answering the others (`gcs_sim` EDGE-012).

A run that is killed leaves its containers behind. The Azure connectors sync every container of the account, so restart
their simulator before the next run, or the leftovers show up as EXTRA.

## How a test decides

Each test makes its own containers (`its-<run>-<name>`), creates a connector, syncs, changes the containers, syncs
again and compares. None of these connectors writes per-object permissions, so who may open a record is who may use the
connector. Where the stack manages that (`GET /api/v1/connectors/<id>/access` answers JSON), a new connector is its
creator's until shared; elsewhere a team connector is open to every member. A personal connector is its creator's
everywhere. Every probed person opens every record. LEAK, DENIED, MISSING, STALE, OUT_OF_SCOPE, EXTRA, DUPLICATE and
UNSETTLED fail the test, and so does a fault that never fired. Tests use manual indexing unless they are about
indexing.

Fifteen people are probed: the admin who creates every connector and fourteen accounts (`osit-*@simcorp.example.com`,
made once and kept).

## Shared cases

| ID | What it guards |
| --- | --- |
| ACC-001 | Who the connector is given to (people, a team, everyone, taken back) is exactly who opens its records; on a stack without that, every member |
| ACC-002 | A personal connector's records are its creator's only |
| SYNC-001 | Add, overwrite, delete, rename, move within and across containers: one incremental sync; overwrite, rename and move keep the record |
| SYNC-002 | A deleted file that comes back has a record again |
| SYNC-003 | Equal content is not a move: copies have their own records, deleting one keeps the others |
| SYNC-004 | A renamed folder: new paths present, old files and folders gone |
| SYNC-005 | Full resync keeps record ids, picks up a file never seen, drops a deleted one |
| SYNC-006 | A new container is picked up; a deleted one's records go after two runs |
| SYNC-007 | A file rewritten under a new name between syncs |
| FLT-001..005 | Container, folder, extension, modified-date and created-date filters, In and Not in (or after and before), and a change of each |
| IDX-001, IDX-002 | Manual indexing, one record indexed on demand; automatic switched to manual |
| EDGE-001 | Unicode (NFC, NFD), emoji, RTL, CJK, URL metacharacters, quotes, spaces, case variants; each streams its own bytes |
| EDGE-004 | More files than one listing page; a full sync whose second page is refused removes nothing; the next sync is right |
| EDGE-005 | A 40 MiB file streams byte for byte |
| EDGE-006 | Throttling (503, and 429 on GCS) during a first sync |
| EDGE-007 | One container fails every request: the others sync, its records are kept, the next run catches up |
| EDGE-008 | A refused credential removes nothing; a working one pasted in catches up |
| EDGE-009 | A run that can read none of its chosen containers does not report success |
| EDGE-010 | A run with a refused credential does not report success |

## Not covered

Search and chat over the records (they need an embedding model), the agent toolsets, Entra ID sign-in (Azure; it needs
an https front for `login.microsoftonline.com`), and the scenario matrix's generic storage cases, which the live suites
run. MinIO and Cloudflare R2 share the S3 connector's base class, not these three; MinIO has its own live-server suite,
and R2 has no integration test.
