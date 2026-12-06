# S3 connector against the S3 simulator: integration tests

The `s3_sim` suite (`s3_sim_*_test.py`, marker `s3_sim`) runs the real PipesHub stack against the
connectors-simulator's S3 simulator (`connsim serve s3`), so it can create what a real bucket or MinIO cannot give on
demand: many buckets in another account, versioned buckets and delete markers, keys with unicode, `../` and `//`
segments, listings of several pages cut off half-way, saved listing positions the store refuses, 503 SlowDown and
5xx answers, keys that are deactivated or rotated, and STS sessions that expire. The live `s3` suite
(`s3_integration_test.py`, the scenario matrix and the others) keeps running against real S3.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes: its
[prerequisites](../../README.md#prerequisites) and the PipesHub login, organization, admin account and graph
database settings in its [environment variables](../../README.md#environment-variables-reference). Then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.s3-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/s3_sim.env; set +a
pytest -m s3_sim -v
```

The `s3-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/s3`). The S3 connector has no endpoint setting, so the override sets
`AWS_ENDPOINT_URL_S3` and `AWS_ENDPOINT_URL_STS` on `pipeshub-ai`: every S3 and STS call of that stack goes to the
simulator, and the live `s3` suite cannot run on it. The tests drive the simulator on `127.0.0.1:8127`.

## How a test decides

`sim_world.py`: each test makes its own buckets (`its3-<run>-<name>`) in the simulator's second AWS account and an
access key whose policy lists and reads only those, creates a connector with that key, syncs, changes the buckets,
syncs again, and compares. The simulator's oracle (`/_sim/s3/expected` for the key) lists every object the key may
list and the folders their keys imply; every one must have exactly one live record, and nothing else may. The
connector writes no per-object permissions, so who may open a record is who may use the connector: on a stack that
manages that (`GET /api/v1/connectors/<id>/access`), its creator plus the people and teams it is given (or everyone);
elsewhere every member of the org. Every probed person opens every record; LEAK, DENIED, MISSING, STALE,
OUT_OF_SCOPE, EXTRA, DUPLICATE and UNSETTLED fail the test. A fault that never fired fails it too. The test removes
its connector, buckets and key afterwards, so it can share a simulator with other connectors.

The probed people are PipesHub accounts the suite makes once (`s3it-*@simcorp.example.com`, kept, as the other
simulator suites keep theirs): the admin who creates every connector, eight members, two people the connector is
given to by name, three members of a team it is given to, and a member of a team it is not.

## Cases

| ID | What it guards | File |
| --- | --- | --- |
| TC-S3SIM-ACC-001 | Fifteen people: not shared, only the creator opens the records; given to two people and a team, exactly those; shared with everyone, all; taken back, those lose them; a full sync re-opens nothing | `s3_sim_access_test.py` |
| TC-S3SIM-ACC-002 | A bucket whose policy denies the key `s3:ListBucket` has no records; objects whose `s3:GetObject` is denied still have records, and opening their content is refused cleanly | `s3_sim_access_test.py` |
| TC-S3SIM-ACC-003 | A bucket policy that starts denying the key removes the bucket's records (strict xfail) | `s3_sim_access_test.py` |
| TC-S3SIM-SYNC-001 | Add, overwrite, delete, rename and move (copy + delete) in one incremental sync; an overwrite and a rename keep their record id; the overwrite streams its new bytes | `s3_sim_sync_test.py` |
| TC-S3SIM-SYNC-002 | Versioned bucket: a new version keeps the record, a delete marker removes it, deleting the marker brings it back | `s3_sim_sync_test.py` |
| TC-S3SIM-SYNC-003 | An object dated before the last sync (a multipart upload started earlier) still arrives | `s3_sim_sync_test.py` |
| TC-S3SIM-SYNC-004 | A full resync keeps every record id, picks up an object it never saw, drops a deleted one | `s3_sim_sync_test.py` |
| TC-S3SIM-SYNC-005 | Eight buckets of nested prefixes; a new bucket arrives incrementally; a deleted bucket's records go after two runs | `s3_sim_sync_test.py` |
| TC-S3SIM-FLT-001 | Bucket Names In, then Not in | `s3_sim_filter_test.py` |
| TC-S3SIM-FLT-002 | Folders In, then Not in | `s3_sim_filter_test.py` |
| TC-S3SIM-FLT-003 | File Extensions In, then Not in | `s3_sim_filter_test.py` |
| TC-S3SIM-FLT-004 | Modified after a cutoff, then before it | `s3_sim_filter_test.py` |
| TC-S3SIM-IDX-001 | Manual indexing: synced, not indexed, one record indexed on demand | `s3_sim_filter_test.py` |
| TC-S3SIM-IDX-002 | Automatic indexing queues records; switched to manual, a new object waits | `s3_sim_filter_test.py` |
| TC-S3SIM-EDGE-001 | Unicode (NFC, NFD), emoji, RTL, CJK, `+&#%?;=`, quotes, spaces, case variants and dot segments each get a record; the keys without dot segments stream their bytes | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-002 | Keys with `.`/`..` segments stream their bytes (strict xfail) | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-003 | `a//b.txt` and folder markers give exactly the folders S3 has, each openable (strict xfail: markers are stored under their key with the slash) | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-004 | 2,050 objects (three listing pages) arrive whole; changes in them sync | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-005 | A listing cut off after its first page keeps it, removes nothing, and the next sync resumes | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-006 | A saved listing position the store refuses (bucket made again) is dropped and the bucket listed from the start | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-007 | 503 SlowDown on listings and reads during a first sync | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-008 | One bucket fails on every request: the others sync, its records are kept, the next clean sync catches up | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-009 | A deactivated key fails the sync and keeps every record; reactivated, it catches up; a rotated key works | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-010 | IAM role mode across accounts (bucket policies name the role) syncs what the role may read; every STS session then ends early, and the next run loses nothing | `s3_sim_edge_test.py` |
| TC-S3SIM-EDGE-011 | A run that can list none of its chosen buckets (key deactivated, Bucket Names set) does not report success (strict xfail) | `s3_sim_edge_test.py` |

## Not covered here

Search and chat over the records (they need an embedding model; the suite runs with manual indexing), objects in
archive storage classes and SSE-C (listed and recorded; the harness reads them), MinIO and Cloudflare R2 (the same
base connector; the simulator serves both and its in-process harness syncs them), and the scenario matrix's
generic storage cases, which the live `s3` suite runs.
