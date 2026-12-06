# Box connector against the Box simulator: integration tests

The `box_sim` suite (`box_sim_*_test.py`, marker `box_sim`) runs the real PipesHub stack against the
connectors-simulator's Box simulator (`connsim serve box`, docs/BOX-SIMULATOR.md there). It creates what a shared Box
account cannot: an enterprise with every way to reach an item (owners, user and group collaborations of every role,
inherited folder grants, access-only and pending invites, open, company and collaborators-only links, inactive,
view-only, deleted and external users, an app user, an admin), Box's enterprise event stream for incremental syncs,
and faults.

## Running it

First set up the integration suite as [integration-tests/README.md](../../README.md) describes. Then:

```bash
deployment/docker-compose/integration/box-sim/make-certs.sh /tmp/box-sim-tls
export BOX_SIM_TLS_DIR=/tmp/box-sim-tls
cd deployment/docker-compose
docker compose -f integration/docker-compose.integration.neo4j.yml -f integration/docker-compose.integration.box-sim.yml up -d
cd ../../integration-tests
set -a; . connectors/box_sim.env; set +a
pytest -m box_sim -v
```

The `box-sim` image is the connectors-simulator's (`docker build -t pipeshub/connectors-simulator:it .` in that
repository, at a commit with `connsim/sources/box`). The Box SDK calls Box's fixed hosts over HTTPS and PipesHub has
no setting to move them, so `box-tls` answers under Box's names (`api.box.com`, `account.box.com`, `upload.box.com`,
`dl.boxcloud.com`, `public.boxcloud.com`) with a certificate from a CA made for the run, and `pipeshub-ai` trusts it
(`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`). The tests drive the simulator's control API on `127.0.0.1:8121`. The override
sets the same trust settings as the SharePoint one; the "Trust every simulator front" step merges their CAs. In CI it runs on shard `connectors-9`.

## How a test decides

`sim_world.py`: each test loads an enterprise (`sim_instances.py`), creates a connector (manual indexing unless the
test is about indexing), syncs, changes the enterprise through the simulator's operations (which log Box's enterprise
events), syncs again, and then every probed person (a PipesHub account with a Box user's login; 17 of them) opens
every record of the connector. That must match the simulator's oracle (`/_sim/box/expected`) exactly. LEAK, DENIED,
MISSING, STALE, OUT_OF_SCOPE, ORPHAN, DUPLICATE, UNSETTLED and any request the simulator does not model fail the
test. ORPHAN is a record of an item that is gone or filtered out that nobody can open any more (below).

Shared links grant nobody in PipesHub, by design (`app/connectors/sources/box/acl.py`, `link_grants`): a company link
lets a member open an item only while holding the link. So a person who reads an item only through a link is never
required to open it, and opening it is not a leak.

The simulator's fault file may be shared with other simulators (one data directory), so the suite faults only Box's
`/2.0/` paths and removes only the rules it added.

## Cases

| ID | What it guards | File |
|---|---|---|
| TC-BOXSIM-ACL-001 | First sync: 17 accounts open exactly what Box lets them read | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-002 | A collaborator's role changed (co-owner, uploader, editor) | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-003 | Group membership added and removed | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-004 | A group collaboration added on and removed from a folder reaches everything below | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-005 | A user deactivated reads nothing; reactivated, reads it all again | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-006 | A user deleted from Box reads nothing | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-007 | An inactive owner's content: hidden, kept available, owner reactivated | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-008 | A pending invite accepted, an access-only invite, a view-only status | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-009 | Open, company and collaborators-only links added, changed and removed grant no one | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-010 | An external collaborator reads what they are invited to (strict xfail, below) | `box_sim_access_test.py` |
| TC-BOXSIM-ACL-011 | An inactive owner's hidden content made available to collaborators again (strict xfail, below) | `box_sim_access_test.py` |
| TC-BOXSIM-SYNC-001 | New items, a new version and renames; a rename keeps the record | `box_sim_sync_test.py` |
| TC-BOXSIM-SYNC-002 | A file moved out of a shared folder; a folder moved into another owner's tree | `box_sim_sync_test.py` |
| TC-BOXSIM-SYNC-003 | Trash removes a file and a folder's tree; restore brings them back | `box_sim_sync_test.py` |
| TC-BOXSIM-SYNC-004 | A purge, a copy, a description change and an ownership transfer | `box_sim_sync_test.py` |
| TC-BOXSIM-SYNC-005 | Collaborations added and removed on a file and a folder | `box_sim_sync_test.py` |
| TC-BOXSIM-SYNC-006 | A full resync keeps record ids, finds an unannounced file and revoke, drops a purged file | `box_sim_sync_test.py` |
| TC-BOXSIM-SYNC-007 | More changes than one event page (500) | `box_sim_sync_test.py` |
| TC-BOXSIM-SYNC-008 | A full resync deletes the record of a purged file (strict xfail, below) | `box_sim_sync_test.py` |
| TC-BOXSIM-FLT-001 | Folders In, then Not in | `box_sim_filter_test.py` |
| TC-BOXSIM-FLT-002 | Owners In (by login), then Not in (by Box id) | `box_sim_filter_test.py` |
| TC-BOXSIM-FLT-003 | File extensions In, then Not in | `box_sim_filter_test.py` |
| TC-BOXSIM-FLT-004 | Created after, then modified before, a date | `box_sim_filter_test.py` |
| TC-BOXSIM-FLT-005 | A narrowed filter deletes the records it newly leaves out (strict xfail, below) | `box_sim_filter_test.py` |
| TC-BOXSIM-IDX-001 | Manual indexing: nothing indexed until one record is indexed on demand | `box_sim_filter_test.py` |
| TC-BOXSIM-IDX-002 | Automatic indexing, then manual: a new file waits | `box_sim_filter_test.py` |
| TC-BOXSIM-EDGE-001 | 429s with Retry-After on folder listings | `box_sim_failure_test.py` |
| TC-BOXSIM-EDGE-002 | Transient 503s on collaborator lists | `box_sim_failure_test.py` |
| TC-BOXSIM-EDGE-003 | Every access token expires between syncs | `box_sim_failure_test.py` |
| TC-BOXSIM-EDGE-004 | The user list fails during an incremental sync: no one gains or loses | `box_sim_failure_test.py` |
| TC-BOXSIM-EDGE-005 | A folder of more than one listing page (1,010 files) | `box_sim_failure_test.py` |

## Known connector behaviour (strict xfails)

- TC-BOXSIM-ACL-010: an external collaborator (a Box account of another enterprise) gets no grant. The connector
  links collaborators through the enterprise's managed user list (`_list_box_users` asks for `user_type='managed'`),
  so the collaborator is never linked. Every other test allows that one difference and nothing else.
- TC-BOXSIM-ACL-011: once an inactive owner's content is hidden, the connector takes its grants off and gives them
  back only when the owner is linked again (`_withhold_hidden_content`, `_restore_newly_linked`). When the admin then
  keeps the content available to existing collaborators, the owner stays inactive and Box logs only `EDIT_USER`, so
  the collaborators never get it back (21 DENIED on the base enterprise).
- TC-BOXSIM-SYNC-008 and TC-BOXSIM-FLT-005: a full sync takes the grants off every record it did not see
  (`app/services/graph_db/common/full_sync_unlink.py`, `unlink_missed`) but deletes none, so the record of a file
  purged while no incremental run read its events, or of an item a narrowed extension or date filter leaves out,
  stays in the graph where nobody can open it. An incremental run deletes a trashed or purged item (SYNC-003, -004),
  and the folder and owner filters delete what they leave out (FLT-001, -002). The other tests allow ORPHAN only
  after such a full sync.

## Simulator fix this suite needed

connectors-simulator `sim/it-box`: `GET /2.0/events?stream_type=admin_logs_streaming&stream_position=now` answered
`next_stream_position: 0` on a freshly loaded enterprise, which Box reads as "all events". The connector takes 0 for
no position (`_take_anchor`, `if next_stream_pos:`), so it never anchored and every incremental run fell back to a
full walk, which hid trash, purge and filter removals behind the full-sync unlink above. Positions now start at a
large base, as a live Box's do.

## Results on a dev stack (2026-12-04, Neo4j)

31 tests: 27 passed and 4 strict xfails as above, after the simulator fix (two runs: the whole suite, then the five
tests the ORPHAN split touched; 45 min of pytest time for the whole suite). Per person (PipesHub opens / Box allows, not
counting link-only items) after TC-BOXSIM-ACL-001: alice 10/10, bob 9/9, carol 9/9, dan 7/7, erin 2/2 (access-only
and pending), frank 0/0 (uploader), gina 2/2, hal 1/1, ivan 2/2, judy 2/2, kim 4/4 (groups only), leo 0/0 (inactive),
mia 2/2 (view-only), ned 0/0, olga 4/4 (admin), pat 0/2 (external, ACL-010), sam 1/1 (login with capitals).

## Not covered here

Webhooks and the realtime path, web links, metadata, comments and tasks (the simulator does not model them), user
login changes, and the simulator's generated enterprise (the `small` preset with its own people): the simulator's
harness (`harness/box/connector_in_process_box.py --generated N`) covers that one in process.
