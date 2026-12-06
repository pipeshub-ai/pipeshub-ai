# Nextcloud connector against the Nextcloud simulator: integration tests

The `nextcloud_sim` suite (`nextcloud_sim_*_test.py`, marker `nextcloud_sim`) runs the real PipesHub stack against
the connectors-simulator's Nextcloud simulator (`connsim serve nextcloud`), so it can create what one real
Nextcloud container in CI cannot: forty accounts, groups and nested teams, group folders with ACLs, external
storages and incoming federated shares that go offline, shares of every kind (user, group, link, pending, expiring,
reshared, download disabled, from a disabled owner), seeded change over time, a maintenance window, 503s and 429s.
The live `nextcloud` suites (`nextcloud_integration_test.py`, `nextcloud_checklist_test.py`,
`nextcloud_review_cases_test.py`, `nextcloud_scenario_matrix_test.py`) keep running against the real
`nextcloud-source` container; the cases they cover (bad and no-filesystem app passwords, remote wipe, external
storage offline through `occ`, notifications, streaming, created times, delete during sync) are not repeated here.

## Running it

Set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.nextcloud-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/nextcloud_sim.env; set +a
pytest -m nextcloud_sim -v                     # the default cases
NEXTCLOUD_SIM_ALL=1 pytest -m nextcloud_sim -v # every case
```

The `nextcloud-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in
that repository, at a commit with `connsim/sources/nextcloud`). It generates its server from seed 42 and the
`small` preset, cut down in the compose file; the suite's probed people (`sim_world.PROBED`) are accounts of that
server. The connector reaches it as `http://nextcloud-sim` (plain http, which the stack allows for Nextcloud with
`PIPESHUB_NEXTCLOUD_ALLOW_INSECURE_HTTP`); the tests drive its control API, and its WebDAV and OCS routes as any
account, on `127.0.0.1:8131`.

## How a test decides

The connector is personal: a person signs in with their own Nextcloud account, and only they read what it syncs.
`sim_world.py`: each test resets the simulator, has one or more people create their own connector (through the API,
logged in as themselves), syncs, changes the server through WebDAV, OCS or the control API, and syncs again. Then
each connector must hold one live record per item its account sees (`/_sim/nextcloud/expected?user=<uid>`: home,
shares received, group folders, storages; files shared with download disabled left out), with the item's name,
parent and etag; its owner must open every record, and every other probed person and the admin none
(`GET /api/v1/knowledgeBase/record/:id`, three records per connector and person). Differences are named MISSING,
STALE, DUPLICATE, WRONG_NAME, WRONG_PARENT, OLD_CONTENT, DENIED, LEAK and UNSETTLED.

## Cases

| ID | File | What it guards |
| --- | --- | --- |
| NC-SIM-ACCESS-01 | access | six people's own connectors on one server; 16 probed people and the admin each open exactly their own records (long: all 16 own one) |
| NC-SIM-ACCESS-02 | access | user, group, link and pending shares, read / edit / reshare permission bits, a reshare, an expiry, a permission change and an unshare (with the reshare made from it), each followed by one incremental sync for sharer, recipient and the reshare's recipient |
| NC-SIM-ACCESS-03 | access | leaving a group drops its group shares, group folder and external storage, a disabled sharer's shares go, and both come back (not in the activity feed: the full sync) |
| NC-SIM-ACCESS-04 | access | a disabled account's own connector fails its incremental and full syncs and removes nothing; enabled again with its password saved again, it matches |
| NC-SIM-ACCESS-05 | access | a federated share that goes offline keeps its records through an incremental and a full sync; back online it matches |
| NC-SIM-SYNC-01 | sync | one incremental sync follows uploads in several activity groups, an edit, a rename, a file move, a folder move, a folder copy, deletes to the trash, a restore and a purge, with unicode and emoji names; renamed and moved files keep their record id |
| NC-SIM-SYNC-02 | sync | a full resync keeps every record id, picks up a file whose download was allowed (no activity) and drops what a group left (no activity) |
| NC-SIM-SYNC-03 | sync | three epochs of seeded changes of every reported kind (create, edit, rename, move, move into a group folder, trash, restore, purge, folder copy, share add and remove), one incremental sync each |
| NC-SIM-SYNC-04 | sync (long) | 120 uploads and 40 moves, read 20 activity rows a page, are caught up in one incremental sync |
| NC-SIM-FLT-01 | filter | Extensions In [txt, md], then Not in [txt]: the change removes and adds |
| NC-SIM-FLT-02 | filter | files renamed across the extension filter go and come in one incremental sync; the filter cleared |
| NC-SIM-FLT-03 | filter (long) | Modified after a cutoff, then before it |
| NC-SIM-IDX-01 | filter | manual indexing: every file synced but waiting, a new one too, until one is indexed on demand |
| NC-SIM-IDX-02 | filter (long) | automatic indexing with the Files indexing filter off: files synced, none queued |
| NC-SIM-FAIL-01 | failure | WebDAV listings answer 503 twice: the first sync retries and matches |
| NC-SIM-FAIL-02 | failure | WebDAV and the activity feed rate limited (429 without Retry-After): incremental and full syncs finish and match |
| NC-SIM-FAIL-03 | failure | maintenance mode during an incremental and a full sync: both fail, nothing removed or added; afterwards the changes made meanwhile arrive |
| NC-SIM-FAIL-04 | failure (long) | a server refusing `Depth: infinity`, listed folder by folder: the wide folder, the deep chain and the edge-case names |

## Not covered here

- A path or folder sync filter: the connector has none (only extensions and modified date).
- A created-date filter: WebDAV gives no creation date to filter on (connector.py, `_get_date_filters`).
- Group-folder ACL rules that deny writing or sharing: the simulator models read rules only, and the connector
  syncs what the account can read.
- Bad, revoked and no-filesystem app passwords, remote wipe, notifications and streaming: the live suites and the
  simulator's in-process harness (`harness/nextcloud/connector_in_process.py` there) cover them.
